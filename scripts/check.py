"""Vérification complète du projet : lint, format, types, frontières, tests.

Usage : `.venv/Scripts/python scripts/check.py` (renvoie 0 si tout passe).
Options : `--fast` saute mypy (boucle d'édition rapide).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = Path(sys.executable).parent
COVERAGE_FLOOR = 90
"""Couverture minimale de `src/invoice_ai` (GRILLE.md, E3). Ne jamais la baisser."""


def steps(fast: bool) -> list[tuple[str, list[str]]]:
    py = sys.executable
    result = [
        ("ruff lint", [py, "-m", "ruff", "check", "src", "tests", "scripts"]),
        ("ruff format", [py, "-m", "ruff", "format", "--check", "src", "tests", "scripts"]),
        ("import-linter", [str(BIN / "lint-imports")]),
        ("fichiers gelés", [py, str(ROOT / "scripts" / "check_frozen.py")]),
        (
            "pytest",
            [py, "-m", "pytest", "--cov=invoice_ai", f"--cov-fail-under={COVERAGE_FLOOR}"],
        ),
    ]
    if not fast:
        result.insert(2, ("mypy", [py, "-m", "mypy"]))
    return result


def main() -> int:
    # PYTHONPATH=src : dans un worktree, le code local passe avant l'install éditable.
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONPATH": str(ROOT / "src"),
    }
    failed = []
    for name, cmd in steps(fast="--fast" in sys.argv):
        start = time.perf_counter()
        proc = subprocess.run(
            cmd,
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        duration = time.perf_counter() - start
        status = "ok" if proc.returncode == 0 else "ÉCHEC"
        print(f"[{status:5}] {name} ({duration:.1f} s)", flush=True)
        if proc.returncode != 0:
            failed.append(name)
            output = (proc.stdout + proc.stderr).strip().splitlines()
            print("\n".join("    " + line for line in output[-40:]), flush=True)
    if failed:
        print(f"check : échec de {', '.join(failed)}")
        return 1
    print("check : tout passe")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
