"""Test de mutation des règles critiques (GRILLE.md, E3).

Usage : `.venv/Scripts/python scripts/mutate.py [--json] [--workers N] [--limit N]`.

Pour chaque module de `MODULES`, crée des mutants par ces opérateurs, un à la fois :
- comparaison inversée (`<` / `>=`, `<=` / `>`, `==` / `!=`, `in` / `not in`, `is` / `is not`) ;
- constante changée (entier `n` → `n + 1`, `True` / `False`, chaîne non vide → chaîne vide) ;
- booléen inversé (`and` / `or`, `not x` → `x`) ;
- appel retiré (une instruction qui n'est qu'un appel devient `pass`).

Chaque mutant est écrit dans une copie de `src/`, puis les tests de `TESTS` tournent contre elle.
Un mutant est tué si un test échoue (code 1) ou si les tests dépassent 10 fois la durée du témoin ;
une erreur de collecte ou d'environnement (codes 2 à 5) n'est pas comptée comme tuée, elle est
publiée à part. Renvoie 0 si chaque module a au moins un mutant et au moins `THRESHOLD` de tués,
et si les erreurs restent sous 10 % des mutants. La dernière ligne de `--json` est lue par `scripts/grille.py`.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULES = (
    "src/invoice_ai/domain/rules.py",
    "src/invoice_ai/domain/approval.py",
    "src/invoice_ai/domain/decision.py",
    "src/invoice_ai/domain/grounding.py",
    "src/invoice_ai/export",  # module ou paquet d'export (A3), muté dès qu'il existe
)
TESTS = (
    "tests/test_rules.py",
    "tests/test_approval.py",
    "tests/test_grounding.py",
    "tests/test_document.py",
    "tests/test_domain_on_synth.py",
    "tests/test_tampering.py",
    "tests/test_evaluation.py",
    "tests/test_pipeline.py",
    "tests/test_api.py",
    "tests/test_export.py",
)
"""Tests qui exercent les modules mutés (ceux qui n'existent pas encore sont ignorés)."""
TEST_ARGS = ("-x", "-q", "-p", "no:cacheprovider", "-m", "not llm")
THRESHOLD = 0.85
TIMEOUT_FACTOR = 10
"""Un mutant compte tué par délai au-delà de 10 fois la durée du témoin le plus lent."""

COMPARE_SWAP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.GtE, ast.GtE: ast.Lt, ast.LtE: ast.Gt, ast.Gt: ast.LtE,
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.In: ast.NotIn, ast.NotIn: ast.In,
    ast.Is: ast.IsNot, ast.IsNot: ast.Is,
}  # fmt: skip


@dataclass(frozen=True)
class Mutant:
    path: Path
    line: int
    kind: str
    source: str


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
            # Mutation en place dans le parent, rendu du source, puis retour au nœud d'origine.
            restore = _swap(parents[node], node, ast.copy_location(replacement, node))
            ast.fix_missing_locations(tree)
            try:
                yield Mutant(path, getattr(node, "lineno", 0), kind, ast.unparse(tree))
            finally:
                restore()


def _decimal(text: str) -> Decimal | None:
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _swap(parent: ast.AST, old: ast.AST, new: ast.AST) -> Callable[[], None]:
    """Remplace `old` par `new` dans `parent` ; renvoie la fonction qui annule."""
    for field, value in ast.iter_fields(parent):
        if value is old:
            setattr(parent, field, new)
            return lambda: setattr(parent, field, old)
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


def tests_to_run() -> list[str]:
    return [t for t in TESTS if (ROOT / t).exists()]


def run_tests(src: Path, timeout: float | None) -> tuple[str, float]:
    """('passe' | 'echec' | 'delai' | 'erreur', durée). Seuls 'echec' et 'delai' tuent un mutant."""
    env = {
        **os.environ,
        "PYTHONPATH": str(src),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    basetemp = src.parent / "tmp"
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", *TEST_ARGS, f"--basetemp={basetemp}", *tests_to_run()],
            cwd=ROOT, env=env, capture_output=True, check=False, timeout=timeout,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return "delai", time.perf_counter() - start
    elapsed = time.perf_counter() - start
    # pytest : 0 tout passe, 1 un test échoue ; 2 à 5 = collecte, erreur interne, usage, rien lancé.
    return {0: "passe", 1: "echec"}.get(proc.returncode, "erreur"), elapsed


def main() -> int:
    as_json = "--json" in sys.argv
    workers = int(sys.argv[sys.argv.index("--workers") + 1]) if "--workers" in sys.argv else 4
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None
    files = module_files()
    all_mutants = [m for f in files for m in mutants(f)][:limit]
    base = Path(tempfile.mkdtemp(prefix="mutate-"))
    copies = []
    for i in range(workers):
        dest = base / f"w{i}" / "src"
        shutil.copytree(ROOT / "src", dest, ignore=shutil.ignore_patterns("__pycache__"))
        copies.append(dest)

    # Témoin : deux passes sans mutation sur toutes les copies en parallèle, sous la charge réelle.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        baseline = list(pool.map(lambda src: [run_tests(src, None) for _ in range(2)], copies))
    if any(outcome != "passe" for runs in baseline for outcome, _ in runs):
        print(f"témoin instable ou rouge sans mutation : {baseline}", file=sys.stderr)
        return 2
    timeout = TIMEOUT_FACTOR * max(elapsed for runs in baseline for _, elapsed in runs)

    def judge(job: tuple[int, Mutant]) -> tuple[Mutant, str]:
        i, mutant = job
        src = copies[i % workers]
        target = src / mutant.path.relative_to(ROOT / "src")
        original = target.read_text(encoding="utf-8")
        target.write_text(mutant.source, encoding="utf-8")
        try:
            return mutant, run_tests(src, timeout)[0]
        finally:
            target.write_text(original, encoding="utf-8")

    # Un fil par copie : chaque copie ne porte qu'un mutant à la fois.
    results: list[tuple[Mutant, str]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        batches = [
            [(i, m) for i, m in enumerate(all_mutants) if i % workers == w] for w in range(workers)
        ]
        for batch in pool.map(lambda batch: [judge(job) for job in batch], batches):
            results += batch
    shutil.rmtree(base, ignore_errors=True)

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
    weak = [
        m for m, s in per_module.items() if not s["total"] or s["killed"] < THRESHOLD * s["total"]
    ]
    survivants = [
        f"{m.path.relative_to(ROOT).as_posix()}:{m.line} {m.kind}"
        for m, outcome in results
        if outcome == "passe"
    ]
    for line in survivants:
        print(f"survivant : {line}")
    for module, s in per_module.items():
        print(
            f"{module} : {s['killed']} / {s['total']} tués, {s['delai']} par délai, {s['erreur']} en erreur"
        )
    print(f"mutants tués : {killed} / {total} ({rate:.0%}), seuil {THRESHOLD:.0%} par module")
    ok = bool(total) and not weak and errors * 10 <= len(results)
    if as_json:
        print(
            json.dumps(
                {
                    "modules": list(per_module),
                    "par_module": per_module,
                    "killed": killed,
                    "total": total,
                    "erreurs": errors,
                    "modules_faibles": weak,
                    "tests": tests_to_run(),
                    "delai_s": round(timeout, 1),
                    "survivants": survivants,
                }
            )
        )
    return 0 if ok else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
