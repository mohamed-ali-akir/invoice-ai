"""Réglages Tesseract : binaire, dossier des modèles, langues.

Surcharges par variables d'environnement :
- `INVOICE_AI_TESSERACT` : chemin du binaire `tesseract` ;
- `INVOICE_AI_TESSDATA` : dossier contenant les `*.traineddata` ;
- `INVOICE_AI_OCR_LANG` : langues Tesseract (défaut `eng+fra`).

Défauts : sous Windows, l'installeur officiel (`C:/Program Files/Tesseract-OCR/tesseract.exe`) s'il
existe, sinon `tesseract` dans le PATH (cas Linux/CI). Modèles : `.tessdata/` à la racine du dépôt
s'il existe (rempli par `scripts/setup_tessdata.py`), sinon le dossier système de Tesseract.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

WINDOWS_DEFAULT = Path("C:/Program Files/Tesseract-OCR/tesseract.exe")
REPO_TESSDATA = Path(__file__).resolve().parents[3] / ".tessdata"
DEFAULT_LANG = "eng+fra"

MAX_PAGES = 50
"""Pages au plus par PDF."""
MAX_PAGE_POINTS = 2000
"""Côté maximal d'une page PDF, en points (A3 : 1191 × 1684)."""
MAX_IMAGE_PIXELS = 40_000_000
"""Pixels au plus par image (PNG, JPEG, chaque image d'un TIFF, page PDF rastérisée)."""
MAX_TIFF_FRAMES = 50
"""Images au plus dans un TIFF multipage."""
TESSERACT_TIMEOUT_S = 60
"""Durée maximale de Tesseract sur une page, en secondes."""


@dataclass(frozen=True)
class TesseractSettings:
    binary: str
    tessdata: Path | None
    lang: str


def load_settings() -> TesseractSettings:
    binary = os.environ.get("INVOICE_AI_TESSERACT")
    if not binary:
        binary = str(WINDOWS_DEFAULT) if WINDOWS_DEFAULT.exists() else "tesseract"

    tessdata_env = os.environ.get("INVOICE_AI_TESSDATA")
    tessdata: Path | None
    if tessdata_env:
        tessdata = Path(tessdata_env)
    elif REPO_TESSDATA.is_dir():
        tessdata = REPO_TESSDATA
    else:
        tessdata = None

    lang = os.environ.get("INVOICE_AI_OCR_LANG") or DEFAULT_LANG
    return TesseractSettings(binary=binary, tessdata=tessdata, lang=lang)


def tesseract_available(settings: TesseractSettings | None = None) -> bool:
    binary = (settings or load_settings()).binary
    return Path(binary).is_file() or shutil.which(binary) is not None
