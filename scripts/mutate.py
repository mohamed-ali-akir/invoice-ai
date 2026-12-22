"""Test de mutation des règles critiques (GRILLE.md, E3).

Usage : `.venv/Scripts/python scripts/mutate.py [--json] [--workers N]` : la mesure entière.
Mesures partielles, pour travailler (code de sortie 3, jamais une note) : `--limit N`,
`--tranche i/n`, `--modifies REF` (mutants des lignes changées depuis REF), `--survivants FICHIER`
(seulement les survivants listés par une sortie précédente).

Pour chaque module de `MODULES`, crée des mutants par ces opérateurs, un à la fois :
- comparaison inversée (`<` / `>=`, `<=` / `>`, `==` / `!=`, `in` / `not in`, `is` / `is not`) ;
- constante changée (entier `n` → `n + 1`, flottant `x` → `x + 0.1`, `True` / `False`, chaîne non
  vide → chaîne vide, ou nombre plus un si elle se lit comme un nombre) ;
- booléen inversé (`and` / `or`, `not x` → `x`) ;
- appel retiré (une instruction qui n'est qu'un appel devient `pass`).

Chaque mutant est écrit dans une copie de `src/`, puis jugé par les tests qui exécutent son
instruction. Un premier témoin lance toute la suite sur le code intact et relève quels tests passent
par chaque ligne (contextes de coverage) : les autres ne peuvent pas voir la mutation, et les lancer
quand même coûtait des heures. Une instruction exécutée à l'import (constante, expression régulière,
valeur par défaut) est jugée par tous les tests qui exécutent son module ou un module qui l'importe.
Un test qui n'observe le mutant que par un sous-processus est perdu : un survivant de trop, jamais un
tué de trop.

Un second témoin lance les tests retenus sur toutes les copies à la fois, sous la charge réelle, et
donne les durées. Un mutant est tué si un test échoue, ou si ses tests dépassent 10 fois leur durée
(30 min au moins), et si ce verdict se reproduit sur le mutant mais pas sur le code intact :
- échec : le test en cause, relancé seul, passe sur le code intact et échoue encore sur le mutant.
  S'il passe seul sur le mutant, l'ordre ou le moment y est pour quelque chose : la même liste, dans
  le même ordre, doit passer sur le code intact puis échouer au même test sur le mutant ;
- délai : la même liste, relancée après tous les autres mutants, passe sur le code intact puis
  dépasse encore le même délai sur le mutant.
Une erreur (collecte, environnement, enfant tué en route) se rejuge une fois ; si elle persiste, le
mutant n'est ni tué ni survivant, il est publié à part.

Renvoie 0 si chaque module a au moins un mutant, au moins `THRESHOLD` de tués et au plus 10 %
d'erreurs, 1 sinon ; 2, sans note, si un témoin est rouge ou si le dépôt change pendant la mesure
(les tests y sont lus en direct). La dernière ligne de `--json` est lue par `scripts/grille.py` ;
elle nomme les survivants, les mutants en erreur et ceux tués par délai, avec le délai accordé. Ce
fichier sert aussi de greffon pytest (`-p mutate`).
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from queue import Queue
from typing import Any

from coverage import CoverageData

ROOT = Path(__file__).resolve().parent.parent
MODULES = (
    "src/invoice_ai/domain/rules.py",
    "src/invoice_ai/domain/approval.py",
    "src/invoice_ai/domain/decision.py",
    "src/invoice_ai/domain/grounding.py",
    "src/invoice_ai/export",  # module ou paquet d'export (A3), muté dès qu'il existe
)
TEST_ARGS = ("-x", "-q", "-p", "no:cacheprovider", "-p", "mutate", "-m", "not llm")
THRESHOLD = 0.85
TIMEOUT_FACTOR = 10
"""Délai d'un passage : 10 fois la durée de ses tests sous charge, `MIN_TIMEOUT_S` au moins."""
MIN_TIMEOUT_S = 1800.0
"""Plancher large : un mutant lent mais fini, qu'aucun test ne voit, doit rester un survivant. Au
moins 10 fois la durée des dix fichiers de tests de l'ancienne mesure (97 s sur un poste chargé)."""
PARTIAL = 3
"""Code de sortie d'une mesure partielle : `grille.py` n'accepte que 0."""

COMPARE_SWAP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.GtE, ast.GtE: ast.Lt, ast.LtE: ast.Gt, ast.Gt: ast.LtE,
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.In: ast.NotIn, ast.NotIn: ast.In,
    ast.Is: ast.IsNot, ast.IsNot: ast.Is,
}  # fmt: skip

Cover = dict[str, dict[int, set[str]]]
"""Fichier de `src` → ligne → contextes (`test|phase`, ou vide pour l'import)."""


# --- Greffon pytest -----------------------------------------------------------------------------

_DURATIONS: dict[str, float] = {}
_FAILED: list[str] = []


def _test_of(nodeid: str) -> str:
    """`tests/test_x.py::test_y[cas]` → `tests/test_x.py::test_y` : tous les cas vont ensemble."""
    return nodeid.split("[")[0]


def pytest_runtest_logreport(report: Any) -> None:
    test = _test_of(report.nodeid)
    _DURATIONS[test] = _DURATIONS.get(test, 0.0) + report.duration
    if report.failed:
        _FAILED.append(test)


def pytest_sessionfinish(session: Any) -> None:
    if out := os.environ.get("MUTATE_OUT"):
        Path(out).write_text(
            json.dumps({"durations": _DURATIONS, "failed": _FAILED}), encoding="utf-8"
        )


# --- Mutants ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Mutant:
    path: Path
    line: int
    kind: str
    change: str
    source: str
    lines: frozenset[int]
    """Lignes dont l'exécution montre que l'instruction mutée a tourné."""
    static: bool
    """Instruction exécutée à l'import du module, hors de toute fonction."""

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.path.name}\n{self.source}".encode()).hexdigest()[:10]

    def __str__(self) -> str:
        where = f"{self.path.relative_to(ROOT).as_posix()}:{self.line}"
        return f"{where} {self.kind} : {self.change} #{self.key}"


def _skip(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Docstrings et annotations ne sont pas du comportement."""
    parent = parents.get(node)
    if (
        isinstance(parent, ast.Expr)
        and isinstance(node, ast.Constant)
        and isinstance(node.value, str)
    ):
        return True
    while parent is not None:
        if isinstance(parent, (ast.arg, ast.AnnAssign)) and node is getattr(
            parent, "annotation", None
        ):
            return True
        if isinstance(parent, ast.FunctionDef) and node is parent.returns:
            return True
        node, parent = parent, parents.get(parent)
    return False


def mutants(path: Path) -> Iterator[Mutant]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    targets = [n for n in ast.walk(tree) if not _skip(n, parents)]
    # Seule l'instruction de premier niveau qui porte le mutant est réécrite à chaque fois.
    written = [ast.unparse(stmt) for stmt in tree.body]
    rank = {n: i for i, stmt in enumerate(tree.body) for n in ast.walk(stmt)}
    for node in targets:
        variants: list[tuple[str, ast.AST]] = []
        if isinstance(node, ast.Compare):
            for i, op in enumerate(node.ops):
                if type(op) in COMPARE_SWAP:
                    new = copy.deepcopy(node)
                    new.ops[i] = COMPARE_SWAP[type(op)]()
                    variants.append(("comparaison", new))
        elif isinstance(node, ast.Constant) and not isinstance(parents.get(node), ast.JoinedStr):
            if isinstance(node.value, bool):
                variants.append(("constante", ast.Constant(not node.value)))
            elif isinstance(node.value, int):
                variants.append(("constante", ast.Constant(node.value + 1)))
            elif isinstance(node.value, float):
                variants.append(("constante", ast.Constant(node.value + 0.1)))
            elif isinstance(node.value, str) and (number := _decimal(node.value)) is not None:
                # Chaîne lue comme un Decimal (tolérance, taux) : autre valeur valide, pas "".
                shifted = number + Decimal(1)
                variants.append(("constante", ast.Constant(str(shifted))))
            elif isinstance(node.value, str) and node.value:
                variants.append(("constante", ast.Constant("")))
        elif isinstance(node, ast.BoolOp):
            other = ast.Or() if isinstance(node.op, ast.And) else ast.And()
            variants.append(("booleen", ast.BoolOp(op=other, values=copy.deepcopy(node.values))))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            variants.append(("booleen", copy.deepcopy(node.operand)))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            variants.append(("appel_retire", ast.Pass()))
        for kind, replacement in variants:
            before = ast.unparse(node)
            lines, static = _reach(node, parents)
            # Mutation en place dans le parent, rendu du source, puis retour au nœud d'origine.
            i = rank[node]
            restore = _swap(parents[node], node, ast.copy_location(replacement, node))
            ast.fix_missing_locations(tree.body[i])
            try:
                yield Mutant(
                    path,
                    getattr(node, "lineno", 0),
                    kind,
                    f"{_short(before)} → {_short(ast.unparse(replacement))}",
                    "\n".join([*written[:i], ast.unparse(tree.body[i]), *written[i + 1 :]]),
                    lines,
                    static,
                )
            finally:
                restore()


def _reach(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> tuple[frozenset[int], bool]:
    """(lignes qui prouvent que l'instruction du nœud a tourné, exécutée à l'import ?).

    L'en-tête de l'instruction (sans son bloc) et les lignes du nœud : plus large que nécessaire,
    donc jamais un test écarté à tort.
    """
    stmt = node
    while not isinstance(stmt, ast.stmt):
        stmt = parents[stmt]
    body = getattr(stmt, "body", None)
    first = min([stmt.lineno, *(d.lineno for d in getattr(stmt, "decorator_list", []))])
    last = body[0].lineno - 1 if isinstance(body, list) else stmt.end_lineno or stmt.lineno
    lines = set(range(first, max(last, stmt.lineno) + 1))
    start = getattr(node, "lineno", stmt.lineno)
    lines |= set(range(start, (getattr(node, "end_lineno", None) or start) + 1))
    outer = parents.get(stmt)
    while outer is not None and not isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)):
        outer = parents.get(outer)
    return frozenset(lines), outer is None


def _short(text: str, size: int = 70) -> str:
    text = " ".join(text.split())
    return text if len(text) <= size else text[: size - 1] + "…"


def _decimal(text: str) -> Decimal | None:
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _swap(parent: ast.AST, old: ast.AST, new: ast.AST) -> Callable[[], None]:
    """Remplace `old` par `new` dans `parent` ; renvoie la fonction qui annule."""
    for name, value in ast.iter_fields(parent):
        if value is old:
            setattr(parent, name, new)
            return lambda: setattr(parent, name, old)
        if isinstance(value, list):
            for i, item in enumerate(value):
                if item is old:
                    value[i] = new
                    return lambda: value.__setitem__(i, old)
    raise ValueError("nœud introuvable dans son parent")


def module_files() -> list[Path]:
    files: list[Path] = []
    for spec in MODULES:
        path = ROOT / spec
        if path.is_dir():
            files += sorted(path.rglob("*.py"))
        elif path.exists() or path.with_suffix(".py").exists():
            files.append(path if path.exists() else path.with_suffix(".py"))
    return files


# --- Choix des tests ----------------------------------------------------------------------------


def read_cover(trace: Path) -> Cover:
    data = CoverageData(str(trace))
    data.read()
    return {
        Path(f).as_posix().rsplit("/src/", 1)[-1]: {
            line: set(contexts) for line, contexts in data.contexts_by_lineno(f).items()
        }
        for f in data.measured_files()
    }


def _in_src(path: Path) -> str:
    return path.relative_to(ROOT / "src").as_posix()


def users_of(module: Path) -> set[str]:
    """Le module et les fichiers de `src` qui l'importent : ses constantes y servent aussi."""
    name = _in_src(module).removesuffix(".py").removesuffix("/__init__").replace("/", ".")
    found = {_in_src(module)}
    for file in (ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            names: set[str] = set()
            if isinstance(node, ast.ImportFrom) and node.module:
                names = {node.module, *(f"{node.module}.{a.name}" for a in node.names)}
            elif isinstance(node, ast.Import):
                names = {a.name for a in node.names}
            if name in names:
                found.add(_in_src(file))
    return found


def tests_for(
    mutant: Mutant, cover: Cover, users: set[str], durations: dict[str, float]
) -> list[str]:
    """Les tests qui exécutent l'instruction mutée, du fichier le plus court au plus long."""
    own = cover.get(_in_src(mutant.path), {})
    contexts = {c for line in mutant.lines for c in own.get(line, ())}
    if mutant.static or "" in contexts:
        contexts = {c for f in users for seen in cover.get(f, {}).values() for c in seen}
    chosen: set[str] = set()
    for context in contexts - {""}:
        nodeid, _, phase = context.rpartition("|")
        chosen.add(_test_of(nodeid))
        if phase != "run":
            # Exécutée par une fixture, peut-être partagée : tout le fichier peut en dépendre.
            prefix = nodeid.split("::")[0] + "::"
            chosen |= {t for t in durations if t.startswith(prefix)}
    return in_order(chosen & durations.keys(), durations)


def in_order(tests: Iterable[str], durations: dict[str, float]) -> list[str]:
    """Le fichier le plus court d'abord ; dans un fichier, l'ordre de la suite (`durations`)."""
    cost: defaultdict[str, float] = defaultdict(float)
    tests = set(tests)
    for test in tests:
        cost[test.split("::")[0]] += durations[test]
    rank = {test: i for i, test in enumerate(durations)}
    return sorted(tests, key=lambda t: (cost[t.split("::")[0]], rank[t]))


# --- Lancement des tests ------------------------------------------------------------------------


@dataclass(frozen=True)
class Run:
    outcome: str
    """'passe' | 'echec' | 'delai' | 'erreur' ; seuls 'echec' et 'delai', reproduits, tuent."""
    seconds: float = 0.0
    durations: dict[str, float] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    output: str = ""


def run_tests(
    src: Path, tests: Sequence[str], timeout: float | None = None, trace: Path | None = None
) -> Run:
    """Lance `tests` contre la copie `src` ; `trace` : relève aussi la couverture par test."""
    work = src.parent
    listed, out = work / "tests.txt", work / "releve.json"
    listed.write_text("\n".join(tests), encoding="utf-8")
    out.unlink(missing_ok=True)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(src), str(Path(__file__).resolve().parent)]),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        # Dossier temporaire neuf à chaque passage : dans un `--basetemp` réutilisé, un fichier
        # encore ouvert (Windows) fait échouer le passage suivant, et son rejeu avec lui.
        "PYTEST_DEBUG_TEMPROOT": str(work),
        "MUTATE_OUT": str(out),
    }
    if (tessdata := ROOT / ".tessdata").is_dir():  # absent des copies, où l'OCR le cherche
        env.setdefault("INVOICE_AI_TESSDATA", str(tessdata))
    command = [sys.executable, "-m", "pytest", *TEST_ARGS]
    if trace is not None:
        env["COVERAGE_FILE"] = str(trace)
        command += ["--cov=invoice_ai", "--cov-context=test", "--cov-report="]
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            [*command, f"@{listed}"], cwd=ROOT, env=env, capture_output=True, check=False,
            timeout=timeout, text=True, encoding="utf-8", errors="replace",
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return Run("delai", time.perf_counter() - start)
    try:
        seen = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}  # absent ou tronqué : l'enfant n'est pas allé au bout
    failed = seen.get("failed", [])
    # pytest : 0 tout passe, 1 un test échoue ; 2 à 5 = collecte, erreur interne, usage, rien lancé.
    # Code 1 sans test en échec relevé : enfant tué ou relevé perdu, pas un test qui détecte.
    outcome = {0: "passe", 1: "echec" if failed else "erreur"}.get(proc.returncode, "erreur")
    return Run(
        outcome, time.perf_counter() - start, seen.get("durations", {}), failed,
        (proc.stdout + proc.stderr)[-3000:],
    )  # fmt: skip


# --- Mesure -------------------------------------------------------------------------------------


def changed_lines(ref: str, path: Path) -> set[int]:
    diff = subprocess.run(
        ["git", "diff", "-U0", ref, "--", str(path)],
        cwd=ROOT, capture_output=True, check=True, text=True, encoding="utf-8",
    ).stdout  # fmt: skip
    hunks = re.findall(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", diff, re.M)
    return {n for start, count in hunks for n in range(int(start), int(start) + int(count or 1))}


def restrict(everything: list[Mutant], args: argparse.Namespace) -> list[Mutant]:
    chosen = everything
    if args.modifies:
        changed = {p: changed_lines(args.modifies, p) for p in {m.path for m in chosen}}
        chosen = [m for m in chosen if m.lines & changed[m.path]]
    if args.survivants:
        # La ligne JSON nomme aussi des mutants tués par délai ou en erreur : ils ne sont pas repris.
        lines = args.survivants.read_text(encoding="utf-8").splitlines()
        named = [" ".join(json.loads(x)["survivants"]) if x.startswith("{") else x for x in lines]
        keys = set(re.findall(r"#([0-9a-f]{10})\b", "\n".join(named)))
        chosen = [m for m in chosen if m.key in keys]
    if args.tranche:
        part, count = map(int, args.tranche.split("/"))
        chosen = chosen[part - 1 :: count]
    return chosen[: args.limit]


def repo_state() -> dict[str, object]:
    """Commit, fichiers modifiés et texte des tests : lus en direct, rien ne doit bouger en route."""

    def git(*command: str) -> str:
        return subprocess.run(
            ["git", *command], cwd=ROOT, capture_output=True, check=False, text=True, encoding="utf-8"
        ).stdout  # fmt: skip

    return {
        "commit": git("rev-parse", "HEAD"),
        **dict.fromkeys(git("status", "--porcelain").splitlines()),
        **{p.relative_to(ROOT).as_posix(): p.read_bytes() for p in (ROOT / "tests").rglob("*.py")},
    }


def measure(
    chosen: list[Mutant], workers: int, base: Path, limits: dict[Mutant, float]
) -> list[tuple[Mutant, str]] | None:
    """Verdict de chaque mutant, ou None si la suite n'est pas verte et stable sans mutation.

    `limits` reçoit le délai accordé aux tests de chaque mutant, en secondes.
    """
    copies: Queue[Path] = Queue()
    sources = [base / f"w{i}" / "src" for i in range(workers)]
    for source in sources:
        shutil.copytree(ROOT / "src", source, ignore=shutil.ignore_patterns("__pycache__"))
        copies.put(source)

    trace = base / "couverture"
    whole = run_tests(sources[0], ["tests"], trace=trace)
    if whole.outcome != "passe":
        print(f"témoin rouge sans mutation : {whole.failed}\n{whole.output}", file=sys.stderr)
        return None
    cover, durations = read_cover(trace), whole.durations
    users = {path: users_of(path) for path in {m.path for m in chosen}}
    tests = {m: tests_for(m, cover, users[m.path], durations) for m in chosen}
    kept = in_order({t for selected in tests.values() for t in selected}, durations)
    print(
        f"témoin : {len(durations)} tests en {whole.seconds:.0f} s, {len(kept)} exécutent les "
        f"{len(chosen)} mutants",
        file=sys.stderr, flush=True,
    )  # fmt: skip
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # Second témoin : les tests retenus, sur toutes les copies à la fois, sous la charge réelle.
        loaded = list(pool.map(lambda source: run_tests(source, kept), sources if kept else []))
        for again in loaded:
            if again.outcome != "passe":
                print(f"témoin instable : {again.failed}\n{again.output}", file=sys.stderr)
                return None
        startup = max((r.seconds - sum(r.durations.values()) for r in loaded), default=0.0)
        slowest = {t: max(r.durations[t] for r in loaded) for t in kept}

        def limit(selected: Sequence[str]) -> float:
            return max(
                MIN_TIMEOUT_S, TIMEOUT_FACTOR * (startup + sum(slowest[t] for t in selected))
            )

        limits.update((m, limit(tests[m])) for m in chosen)

        def play(selected: Sequence[str], mutant: Mutant | None = None) -> Run:
            """Lance `selected` dans une copie libre, sur `mutant` ou sur le code intact."""
            source = copies.get()
            try:
                if mutant is None:
                    return run_tests(source, selected, limit(selected))
                target = source / mutant.path.relative_to(ROOT / "src")
                original = target.read_text(encoding="utf-8")
                try:
                    target.write_text(mutant.source, encoding="utf-8")
                    return run_tests(source, selected, limit(selected))
                finally:
                    target.write_text(original, encoding="utf-8")
            finally:
                copies.put(source)

        def survivor(mutant: Mutant, why: str = "") -> Run:
            print(f"survivant : {mutant}{why}", flush=True)
            return Run("passe")

        def judge(mutant: Mutant) -> Run:
            if not tests[mutant]:
                return Run("passe")  # instruction qu'aucun test n'exécute : rien ne peut la tuer
            run = play(tests[mutant], mutant)
            return survivor(mutant) if run.outcome == "passe" else run

        def rejudge(mutant: Mutant, first: Run) -> Run:
            """Second et dernier essai d'un délai ou d'une erreur."""
            if first.outcome not in ("delai", "erreur"):
                return first
            if first.outcome == "delai" and play(tests[mutant]).outcome != "passe":
                return survivor(mutant, " (délai non retenu : le code intact échoue aussi)")
            again = judge(mutant)
            # Un délai qui suit une erreur n'a été vu qu'une fois : l'erreur reste.
            return first if again.outcome == "delai" else again

        def confirm(mutant: Mutant, run: Run) -> Run:
            """Un échec ne tue que s'il se reproduit sur le mutant, et jamais sans la mutation."""
            if run.outcome != "echec":
                return run
            killer = run.failed[0]
            if killer not in doubtful:
                if play([killer], mutant).outcome == "echec":
                    return run
                # Il passe seul : l'échec tient à l'ordre ou au moment. Même liste, même ordre.
                if play(tests[mutant]).outcome == "passe":
                    again = play(tests[mutant], mutant)
                    if again.outcome == "echec" and again.failed[0] == killer:
                        return run
            return survivor(mutant, f" (échec non retenu : {killer})")

        # Chaque contrôle sur le code intact se place entre deux essais du mutant : une panne ou une
        # surcharge qui couvre les deux essais le couvre aussi, et le verdict n'est pas retenu.
        runs = list(pool.map(judge, chosen))
        runs = list(pool.map(rejudge, chosen, runs))
        killers = sorted({r.failed[0] for r in runs if r.outcome == "echec"})
        alone = pool.map(lambda test: play([test]).outcome, killers)
        doubtful = {t for t, outcome in zip(killers, alone, strict=True) if outcome != "passe"}
        for test in sorted(doubtful):
            print(f"échoue seul sans mutation, ne tue rien : {test}", flush=True)
        runs = list(pool.map(confirm, chosen, runs))
    return [(m, r.outcome) for m, r in zip(chosen, runs, strict=True)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Test de mutation des règles critiques (E3)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--workers", type=int, default=min(12, max(2, (os.cpu_count() or 4) // 2)))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--tranche", metavar="i/n")
    parser.add_argument("--modifies", metavar="REF")
    parser.add_argument("--survivants", type=Path, metavar="FICHIER")
    args = parser.parse_args(argv)
    options = (args.limit, args.tranche, args.modifies, args.survivants)
    partial = any(option is not None for option in options)  # `--limit 0` compris
    before = repo_state()
    files = module_files()
    chosen = restrict([m for f in files for m in mutants(f)], args)
    limits: dict[Mutant, float] = {}
    base = Path(tempfile.mkdtemp(prefix="mutate-"))
    try:
        results = measure(chosen, args.workers, base, limits)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    if results is None:
        return 2
    changed = {name for name, _ in repo_state().items() ^ before.items()}
    if changed:
        names = ", ".join(sorted(changed))
        print(f"dépôt modifié pendant la mesure, pas de note : {names}", file=sys.stderr)
        return 2

    per_module: dict[str, dict[str, int]] = {
        f.relative_to(ROOT).as_posix(): {"killed": 0, "total": 0, "delai": 0, "erreur": 0}
        for f in files
    }
    for mutant, outcome in results:
        stats = per_module[mutant.path.relative_to(ROOT).as_posix()]
        if outcome == "erreur":
            stats["erreur"] += 1  # hors dénominateur, publié : ce n'est pas un test qui détecte
            continue
        stats["total"] += 1
        stats["killed"] += outcome in ("echec", "delai")
        stats["delai"] += outcome == "delai"
    killed = sum(s["killed"] for s in per_module.values())
    total = sum(s["total"] for s in per_module.values())
    errors = sum(s["erreur"] for s in per_module.values())
    rate = killed / total if total else 0.0
    # Les erreurs sortent du dénominateur : plafonnées dans chaque module, sans quoi un petit module
    # serait noté sur une poignée de mutants.
    weak = [
        m
        for m, s in per_module.items()
        if not s["total"]
        or s["killed"] < THRESHOLD * s["total"]
        or s["erreur"] * 10 > s["total"] + s["erreur"]
    ]
    for module, s in per_module.items():
        print(
            f"{module} : {s['killed']} / {s['total']} tués, {s['delai']} par délai, {s['erreur']} en erreur"
        )
    print(f"mutants tués : {killed} / {total} ({rate:.0%}), seuil {THRESHOLD:.0%} par module")
    ok = bool(total) and not weak
    if args.json:
        print(
            json.dumps(
                {
                    "modules": list(per_module),
                    "par_module": per_module,
                    "killed": killed,
                    "total": total,
                    "erreurs": errors,
                    "modules_faibles": weak,
                    "partiel": partial,
                    "delai_max_s": round(max(limits.values(), default=0.0), 1),
                    "tues_par_delai": {
                        str(m): round(limits[m], 1) for m, outcome in results if outcome == "delai"
                    },
                    "en_erreur": [str(m) for m, outcome in results if outcome == "erreur"],
                    "survivants": [str(m) for m, outcome in results if outcome == "passe"],
                }
            )
        )
    return PARTIAL if partial else (0 if ok else 1)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
