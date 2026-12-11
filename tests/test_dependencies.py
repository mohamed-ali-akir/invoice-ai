"""Chaîne de dépendances (GRILLE.md, C5) : verrou à jour, actions épinglées."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _name(requirement: str) -> str:
    return re.split(r"[<>=!~\[; ]", requirement, maxsplit=1)[0].lower().replace("_", "-")


def test_every_runtime_dependency_is_locked_with_hashes() -> None:
    """`requirements.lock` (pip-compile --generate-hashes) couvre chaque dépendance déclarée :
    une dépendance ajoutée à pyproject.toml sans régénérer le verrou fait échouer ce test."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    pinned = {
        m.group(1).lower().replace("_", "-"): m.group(2)
        for m in re.finditer(r"^([A-Za-z0-9_.-]+)==(\S+) \\$", lock, re.M)
    }
    missing = [r for r in project["dependencies"] if _name(r) not in pinned]
    assert not missing, f"à verrouiller (pip-compile) : {missing}"
    blocks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", lock)
    assert all("--hash=sha256:" in b for b in blocks if "==" in b.split("\n", 1)[0])


def test_github_actions_are_pinned_by_commit() -> None:
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        uses = re.findall(r"uses:\s*([^\s#]+)", workflow.read_text(encoding="utf-8"))
        loose = [u for u in uses if not u.startswith("./") and not re.search(r"@[0-9a-f]{40}$", u)]
        assert not loose, f"{workflow.name} : action non épinglée par empreinte : {loose}"
