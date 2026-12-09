"""PostToolUse (Edit|Write) : formate et corrige automatiquement le fichier Python modifié."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"

payload = json.load(sys.stdin)
file_path = payload.get("tool_input", {}).get("file_path", "")
if file_path.endswith(".py") and Path(file_path).exists():
    subprocess.run([str(PY), "-m", "ruff", "check", "--fix", "-q", file_path], check=False)
    subprocess.run([str(PY), "-m", "ruff", "format", "-q", file_path], check=False)
