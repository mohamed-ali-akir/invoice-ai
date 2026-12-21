"""L'outil de mutation (scripts/mutate.py) ne compte tué que ce qu'un test détecte vraiment.

Projets jouets aux verdicts connus d'avance : ils échouent si le choix des tests par couverture perd
un test utile, si un test qui échoue sans mutation ou un incident vu une seule fois tue un mutant, ou
si une mesure partielle peut passer pour la note.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("mutate", ROOT / "scripts" / "mutate.py")
assert _spec is not None and _spec.loader is not None
mutate: Any = importlib.util.module_from_spec(_spec)
sys.modules["mutate"] = mutate  # dataclass relit son module par ce nom
_spec.loader.exec_module(mutate)

RULES_PATH = "src/invoice_ai/domain/rules.py"
RULES = """\
LIMIT = 3


def allowed(n):
    return n < LIMIT


def forgotten(n):
    return n > 1


def ordered(n):
    return n == 5
"""

TOY = {
    "src/invoice_ai/__init__.py": "",
    "src/invoice_ai/domain/__init__.py": "",
    RULES_PATH: RULES,
    "src/invoice_ai/pipeline.py": """\
from invoice_ai.domain.rules import LIMIT, allowed


def run(n):
    return allowed(n), LIMIT
""",
    # Seul test de `allowed` et de LIMIT, et il ne passe que par un autre module.
    "tests/test_run.py": """\
from invoice_ai.pipeline import run


def test_run():
    assert run(2) == (True, 3) and run(3) == (False, 3)
""",
    # `test_second` ne passe qu'après `test_first` : seul, il échoue sans aucune mutation.
    "tests/test_order.py": """\
from invoice_ai.domain.rules import allowed, ordered

SEEN = []


def test_first():
    SEEN.append(allowed(1))


def test_second():
    assert SEEN and ordered(5)
""",
}


INCIDENTS = ("sleeps", "fails", "dies", "shared")
ONCE = {
    "src/invoice_ai/__init__.py": "",
    "src/invoice_ai/domain/__init__.py": "",
    # Un seul mutant par fonction : True → False.
    RULES_PATH: "\n\n".join(f"def {f}():\n    return True\n" for f in (*INCIDENTS, "seen")),
    # Aucun de ces tests ne vérifie le résultat : le mutant n'en rate un qu'au premier passage.
    "tests/test_once.py": """\
import os
import time
from pathlib import Path

from invoice_ai.domain import rules


def first(name):
    mark = Path(__file__).with_name(name)
    if getattr(rules, name)() or mark.exists():
        return False
    mark.touch()
    return True


def test_sleeps():
    if first("sleeps"):
        time.sleep(60)


def test_fails():
    assert not first("fails")


def test_dies():
    if first("dies"):
        os._exit(1)
""",
    # Le mutant de `shared` est jugé sans `test_cleaner`, qui n'exécute que `seen` : la victime
    # échoue alors avec ou sans mutation, et passe toujours seule.
    "tests/test_order.py": """\
from invoice_ai.domain import rules

LEFT = []


def test_polluter():
    LEFT.append(rules.shared())


def test_cleaner():
    assert rules.seen()
    LEFT.clear()


def test_victim():
    rules.shared()
    assert not LEFT
""",
}


def _install(root: Path, files: dict[str, str], patch: pytest.MonkeyPatch) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    patch.setattr(mutate, "ROOT", root)
    patch.setattr(mutate, "MODULES", (RULES_PATH,))
    # Les pytest enfants n'ont besoin que de la couverture : deux fois plus courts sans le reste.
    patch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    patch.setenv("PYTEST_PLUGINS", "pytest_cov")


@pytest.fixture
def toy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _install(tmp_path, TOY, monkeypatch)
    return tmp_path


@pytest.fixture(scope="module")
def once(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Une seule vraie mesure pour tous les incidents."""
    root, out = tmp_path_factory.mktemp("once"), io.StringIO()
    with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stdout(out):
        _install(root, ONCE, patch)
        patch.setattr(mutate, "MIN_TIMEOUT_S", 2.0)
        patch.setattr(mutate, "TIMEOUT_FACTOR", 3)
        mutate.main(["--json", "--workers", "3"])
    struck = {p.name for p in (root / "tests").iterdir() if not p.suffix}
    return json.loads(out.getvalue().splitlines()[-1]) | {"struck": struck}


@pytest.mark.parametrize("incident", INCIDENTS)
def test_an_incident_seen_once_kills_nothing(once: dict[str, Any], incident: str) -> None:
    line = ONCE[RULES_PATH].splitlines().index(f"def {incident}():") + 2
    assert [s for s in once["survivants"] if f"rules.py:{line} " in s]


def test_a_failure_that_comes_back_still_kills(once: dict[str, Any]) -> None:
    assert once["struck"] == {"sleeps", "fails", "dies"}  # sans quoi la mesure ne prouve rien
    assert (once["killed"], once["total"], once["erreurs"]) == (1, 5, 0)  # `seen` seulement


TRIALS = (
    # passages successifs du mutant ; du code intact, avec les mêmes tests ; verdict
    (("delai", "delai"), "passe", "delai"),  # vraie boucle sans fin
    (("delai", "delai"), "delai", "passe"),  # machine chargée : le code intact expire aussi
    (("delai", "echec a", "echec a"), "passe", "echec"),
    (("erreur", "erreur"), "passe", "erreur"),
    (("erreur", "delai"), "passe", "erreur"),  # délai vu une seule fois
    (("echec a", "passe", "echec a"), "passe", "echec"),  # tué par la liste, pas par `a` seul
    (("echec a", "passe", "echec b"), "passe", "passe"),  # deux échecs passagers
)


def test_only_a_verdict_seen_twice_kills_and_the_trace_names_it(
    toy: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Une fonction, donc un mutant et deux tests `a` et `b`, par ligne de `TRIALS`."""
    rules = "\n\n".join(f"def f{i}():\n    return True\n" for i in range(len(TRIALS)))
    (toy / RULES_PATH).write_text(rules, encoding="utf-8")
    everything = list(mutate.mutants(toy / RULES_PATH))
    contexts = {m.line: {f"{i}::a|run", f"{i}::b|run"} for i, m in enumerate(everything)}
    passages = [iter(mutated) for mutated, _, _ in TRIALS]
    order: list[int] = []

    def run_tests(
        src: Path, tests: list[str], timeout: float | None = None, trace: Any = None
    ) -> Any:
        if timeout is None:  # les deux témoins
            return mutate.Run("passe", durations={c[:4]: 0.0 for t in contexts.values() for c in t})
        trial = int(tests[0][0])
        if (src / "invoice_ai/domain/rules.py").read_text(encoding="utf-8") == rules:
            return mutate.Run(TRIALS[trial][1])
        order.append(trial)
        outcome, _, test = next(passages[trial]).partition(" ")
        return mutate.Run(outcome, failed=[f"{trial}::{test}"] if test else [])

    monkeypatch.setattr(mutate, "run_tests", run_tests)
    monkeypatch.setattr(mutate, "read_cover", lambda _: {"invoice_ai/domain/rules.py": contexts})
    mutate.main(["--json", "--workers", "2"])
    out = capsys.readouterr().out
    data = json.loads(out.splitlines()[-1])
    named = {
        verdict: [
            str(m) for m, trial in zip(everything, TRIALS, strict=True) if trial[2] == verdict
        ]
        for verdict in ("passe", "erreur", "delai")
    }
    assert data["survivants"] == named["passe"]
    assert set(order[: len(TRIALS)]) == set(range(len(TRIALS)))  # seconds essais après les premiers
    assert (data["killed"], data["total"], data["en_erreur"]) == (3, 5, named["erreur"])
    assert data["tues_par_delai"] == dict.fromkeys(named["delai"], mutate.MIN_TIMEOUT_S)
    assert data["delai_max_s"] == mutate.MIN_TIMEOUT_S
    # `--survivants` relit cette sortie sans reprendre les délais ni les erreurs qu'elle nomme.
    (toy / "avant.txt").write_text(out, encoding="utf-8")
    again = mutate.restrict(everything, _args(survivants=toy / "avant.txt"))
    assert [str(m) for m in again] == named["passe"]


@pytest.mark.parametrize("record", ["", '{"failed": []}'])
def test_a_child_killed_on_the_way_detects_nothing(
    toy: Path, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """Code 1 sans test en échec relevé : taskkill, ou relevé tronqué."""

    def child(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        (toy / "releve.json").write_text(record, encoding="utf-8")
        return subprocess.CompletedProcess(command, 1, "", "")

    monkeypatch.setattr(subprocess, "run", child)
    assert mutate.run_tests(toy / "src", ["tests"]).outcome == "erreur"


def test_a_file_still_open_does_not_fail_the_next_run(toy: Path) -> None:
    """Windows : dans un `--basetemp` réutilisé, le passage suivant échoue, et son rejeu aussi."""
    test = "def test_tmp(tmp_path):\n    (tmp_path / 'left').touch()\n"
    (toy / "tests/test_tmp.py").write_text(test, encoding="utf-8")
    assert mutate.run_tests(toy / "src", ["tests/test_tmp.py"]).outcome == "passe"
    with next(toy.rglob("left")).open():
        assert mutate.run_tests(toy / "src", ["tests/test_tmp.py"]).outcome == "passe"


def test_copies_use_the_ocr_models_of_the_repo(toy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[str | None] = []

    def child(command: list[str], env: dict[str, str], **_: Any) -> Any:
        given.append(env.get("INVOICE_AI_TESSDATA"))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.delenv("INVOICE_AI_TESSDATA", raising=False)
    monkeypatch.setattr(subprocess, "run", child)
    mutate.run_tests(toy / "src", ["tests"])
    (toy / ".tessdata").mkdir()
    mutate.run_tests(toy / "src", ["tests"])
    assert given == [None, str(toy / ".tessdata")]


def test_errors_are_capped_in_each_module(
    toy: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Une erreur sur 6 mutants ici, sur 46 en tout : le grand module ne couvre pas le petit."""
    large = "src/invoice_ai/domain/large.py"
    (toy / large).write_text("".join(f"V{i} = {i}\n" for i in range(40)), encoding="utf-8")
    monkeypatch.setattr(mutate, "MODULES", (RULES_PATH, large))
    monkeypatch.setattr(
        mutate,
        "measure",
        lambda chosen, *_: [(chosen[0], "erreur"), *((m, "echec") for m in chosen[1:])],
    )
    assert mutate.main(["--json"]) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["modules_faibles"] == [RULES_PATH]


def test_a_repo_that_moves_during_the_measure_gives_no_result(
    toy: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def git(*command: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "core.hooksPath=.")
        subprocess.run(["git", *identity, *command], cwd=toy, check=True)

    def measure(chosen: list[Any], *_: Any) -> list[tuple[Any, str]]:
        # Déjà hors de git au départ : `git status` ne dit rien d'un nouveau changement.
        (toy / "tests/test_run.py").write_text("", encoding="utf-8")
        (toy / "new.txt").touch()
        git("commit", "-q", "--allow-empty", "-m", "x")
        return [(m, "echec") for m in chosen]

    git("init", "-q")
    monkeypatch.setattr(mutate, "measure", measure)
    assert mutate.main(["--json"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "pas de note : ?? new.txt, commit, tests/test_run.py" in err


def test_known_mutants_get_the_right_verdict(toy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = mutate.main(["--json", "--workers", "2"])
    out = capsys.readouterr().out
    data = json.loads(out.splitlines()[-1])
    survivors = {s.split(" #")[0].split("rules.py:")[1] for s in data["survivants"]}
    assert survivors == {
        "9 comparaison : n > 1 → n <= 1",  # aucun test ne passe par `forgotten`
        "9 constante : 1 → 2",
        "13 comparaison : n == 5 → n != 5",  # `test_second` échoue aussi sans mutation
        "13 constante : 5 → 6",
    }
    assert (data["killed"], data["total"], data["erreurs"]) == (2, 6, 0)
    assert "échoue seul sans mutation, ne tue rien : tests/test_order.py::test_second" in out
    assert (code, data["partiel"]) == (1, False)  # 2 sur 6 : sous le seuil


def test_red_suite_gives_no_result(toy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (toy / "tests/test_red.py").write_text("def test_red():\n    assert False\n", encoding="utf-8")
    assert mutate.main(["--json", "--workers", "1"]) == 2
    assert capsys.readouterr().out == ""


def _args(**options: Any) -> argparse.Namespace:
    names = ("limit", "tranche", "modifies", "survivants")
    return argparse.Namespace(**{**dict.fromkeys(names), **options})


def test_partial_runs_never_look_like_the_official_one(
    toy: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mutate, "measure", lambda chosen, *_: [(m, "echec") for m in chosen])
    assert mutate.main(["--json"]) == 0  # tout tué, mesure entière : la note
    listed = toy / "avant.txt"
    listed.write_text(str(next(iter(mutate.mutants(mutate.module_files()[0])))), encoding="utf-8")
    for partial in (
        ["--limit", "0"],
        ["--limit", "6"],
        ["--tranche", "1/1"],
        ["--survivants", str(listed)],
    ):
        capsys.readouterr()
        assert mutate.main(["--json", *partial]) == mutate.PARTIAL
        assert json.loads(capsys.readouterr().out.splitlines()[-1])["partiel"] is True


def test_slices_cover_every_mutant_once() -> None:
    everything = [m for f in mutate.module_files() for m in mutate.mutants(f)]
    slices = [mutate.restrict(everything, _args(tranche=f"{i}/6")) for i in range(1, 7)]
    assert sorted(m.key for part in slices for m in part) == sorted(m.key for m in everything)
    assert len({m.key for m in everything}) == len(everything)
