"""Échoue si un fichier gelé (règle 10 de GRILLE.md) a changé sans nouvelle empreinte relue.

Appelé par `check.py`, donc avant chaque commit et en CI : une modification d'un fichier gelé
faite par le shell (hors du hook qui garde Edit et Write) ne peut plus arriver sur `main` sans
passer par la relecture neuve et `grille.py --figer`. La comparaison est celle de `grille.py`.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import grille


def main() -> int:
    errors = grille.check_frozen()
    for error in errors:
        print(f"gel : {error}")
    if errors:
        print("relecture neuve, puis chemin dans .claude/boucle/deverrou et grille.py --figer")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
