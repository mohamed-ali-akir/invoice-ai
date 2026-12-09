"""Installe les modèles Tesseract dans `.tessdata/` (eng, osd copiés en local ; fra en ligne).

Usage : `python scripts/setup_tessdata.py`. Idempotent : ne retélécharge pas un fichier présent.
"""

from __future__ import annotations

import shutil
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / ".tessdata"
SYSTEM_DIRS = [
    Path("C:/Program Files/Tesseract-OCR/tessdata"),
    Path("/usr/share/tesseract-ocr/5/tessdata"),
    Path("/usr/share/tesseract-ocr/4.00/tessdata"),
]
REMOTE = "https://github.com/tesseract-ocr/tessdata_best/raw/main/{lang}.traineddata"


def install(lang: str) -> str:
    dest = TARGET / f"{lang}.traineddata"
    if dest.exists():
        return "déjà là"
    for directory in SYSTEM_DIRS:
        source = directory / dest.name
        if source.exists():
            shutil.copyfile(source, dest)
            return f"copié depuis {directory}"
    urllib.request.urlretrieve(REMOTE.format(lang=lang), dest)
    return "téléchargé"


def main() -> int:
    TARGET.mkdir(exist_ok=True)
    for lang in ("eng", "osd", "fra"):
        print(f"{lang}: {install(lang)}")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
