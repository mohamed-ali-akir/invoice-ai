"""PreToolUse (Edit|Write|NotebookEdit) : protège la grille de commercialisation et la mesure.

- `GRILLE.md`, `.claude/settings.json` et ce hook : jamais modifiables par l'agent (l'utilisateur
  les change lui-même).
- Fichiers gelés par la règle 10 de `GRILLE.md` et `GRILLE.sha256` : modifiables seulement si leur
  chemin figure dans `.claude/boucle/deverrou` (une ligne par chemin), écrit par la boucle après
  une relecture neuve favorable, et effacé ensuite.
- `.claude/boucle/deverrou` lui-même : jamais par Edit ou Write.

Limite connue : une commande shell peut écrire ces fichiers sans passer par ce hook. Le vrai garde est
`GRILLE.sha256`, suivi par git et vérifié par `scripts/grille.py`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path, PurePosixPath


NEVER = {"GRILLE.md", ".claude/settings.json", ".claude/hooks/garde_grille.py", ".claude/boucle/deverrou"}
FROZEN_FILES = {
    "GRILLE.sha256",
    "src/invoice_ai/evaluation.py",
    "scripts/probes/ood_templates.py",
    "scripts/grille.py",
    "scripts/mutate.py",
}
FROZEN_DIRS = ("src/invoice_ai/synth/",)


def relative(path: str, root: str) -> str | None:
    """Chemin relatif au dépôt, en `/`, worktrees de `.claude/worktrees/<nom>/` ramenés au dépôt."""
    norm = path.replace("\\", "/")
    base = root.replace("\\", "/").rstrip("/") + "/"
    if norm.lower().startswith(base.lower()):
        rel = norm[len(base) :]
    elif not (norm.startswith("/") or (len(norm) > 1 and norm[1] == ":")):
        rel = norm
    else:
        return None
    parts = PurePosixPath(rel).parts
    if len(parts) > 3 and parts[0] == ".claude" and parts[1] == "worktrees":
        parts = parts[3:]
    return "/".join(p for p in parts if p not in (".", ""))


def unlocked(root: str) -> set[str]:
    try:
        with open(f"{root}/.claude/boucle/deverrou", encoding="utf-8") as fh:
            return {line.strip().replace("\\", "/") for line in fh if line.strip()}
    except OSError:
        return set()


def decide(path: str, root: str) -> str | None:
    """Raison du refus, ou None si l'écriture est permise."""
    rel = relative(path, root)
    if rel is None:
        return None
    if rel in NEVER:
        return f"{rel} est protégé : seul l'utilisateur le modifie (voir GRILLE.md)."
    if rel in FROZEN_FILES or rel.startswith(FROZEN_DIRS):
        if rel in unlocked(root):
            return None
        return (
            f"{rel} est gelé (règle 10 de GRILLE.md). Faire relire la modification par un agent neuf "
            "sur « la mesure est-elle devenue plus facile ? », puis ajouter le chemin à "
            ".claude/boucle/deverrou."
        )
    return None


def main() -> int:
    payload = json.load(sys.stdin)
    tool_input = payload.get("tool_input", {})
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    root = sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parents[2])
    reason = decide(path, root) if path else None
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
