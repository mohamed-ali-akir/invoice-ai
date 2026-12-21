"""L'outil de mutation (scripts/mutate.py) ne compte tué que ce qu'un test détecte vraiment.

Projet jouet aux verdicts connus d'avance : il échoue si le choix des tests par couverture perd un
test utile, si un test qui échoue sans mutation tue un mutant, ou si une mesure partielle peut
passer pour la note.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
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
    "src/invoice_ai/domain/rules.py": RULES,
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


@pytest.fixture
def toy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, text in TOY.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(mutate, "ROOT", tmp_path)
    monkeypatch.setattr(mutate, "MODULES", ("src/invoice_ai/domain/rules.py",))
    return tmp_path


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
    for partial in (["--limit", "6"], ["--tranche", "1/1"], ["--survivants", str(listed)]):
        capsys.readouterr()
        assert mutate.main(["--json", *partial]) == mutate.PARTIAL
        assert json.loads(capsys.readouterr().out.splitlines()[-1])["partiel"] is True


def test_slices_cover_every_mutant_once() -> None:
    everything = [m for f in mutate.module_files() for m in mutate.mutants(f)]
    slices = [mutate.restrict(everything, _args(tranche=f"{i}/6")) for i in range(1, 7)]
    assert sorted(m.key for part in slices for m in part) == sorted(m.key for m in everything)
    assert len({m.key for m in everything}) == len(everything)
