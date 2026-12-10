"""Hook PreToolUse qui protège GRILLE.md et les fichiers gelés de la mesure."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / ".claude" / "hooks" / "garde_grille.py"


def run(root: Path, file_path: str) -> subprocess.CompletedProcess[str]:
    payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": file_path}})
    return subprocess.run(
        [sys.executable, str(HOOK), str(root)],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_grid_and_settings_are_never_writable(tmp_path: Path) -> None:
    (tmp_path / ".claude" / "boucle").mkdir(parents=True)
    (tmp_path / ".claude" / "boucle" / "deverrou").write_text("GRILLE.md\n", encoding="utf-8")
    for rel in (
        "GRILLE.md",
        ".claude/settings.json",
        ".claude/hooks/garde_grille.py",
        ".claude/boucle/deverrou",
    ):
        result = run(tmp_path, str(tmp_path / rel))
        assert result.returncode == 2, rel
        assert "protégé" in result.stderr


def test_frozen_files_need_an_unlock(tmp_path: Path) -> None:
    target = str(tmp_path / "src" / "invoice_ai" / "synth" / "degrade.py")
    assert run(tmp_path, target).returncode == 2
    assert run(tmp_path, str(tmp_path / "src" / "invoice_ai" / "evaluation.py")).returncode == 2
    (tmp_path / ".claude" / "boucle").mkdir(parents=True)
    (tmp_path / ".claude" / "boucle" / "deverrou").write_text(
        "src/invoice_ai/synth/degrade.py\n", encoding="utf-8"
    )
    assert run(tmp_path, target).returncode == 0
    assert run(tmp_path, str(tmp_path / "src" / "invoice_ai" / "evaluation.py")).returncode == 2


def test_worktree_paths_are_mapped_to_the_repository(tmp_path: Path) -> None:
    target = tmp_path / ".claude" / "worktrees" / "agent-1" / "GRILLE.md"
    assert run(tmp_path, str(target)).returncode == 2
    synth = (
        tmp_path / ".claude" / "worktrees" / "agent-1" / "src" / "invoice_ai" / "synth" / "raw.py"
    )
    assert run(tmp_path, str(synth)).returncode == 2


def test_other_files_are_free(tmp_path: Path) -> None:
    assert (
        run(tmp_path, str(tmp_path / "src" / "invoice_ai" / "domain" / "rules.py")).returncode == 0
    )
    assert run(tmp_path, str(tmp_path / "README.md")).returncode == 0
    assert run(tmp_path, "C:/ailleurs/GRILLE.md").returncode == 0
