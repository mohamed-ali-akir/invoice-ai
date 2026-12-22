"""Appel de Tesseract (`image_to_data`) et conversion en mots avec confiance et boîtes."""

from __future__ import annotations

import os
import re
from typing import Any

import pytesseract
from PIL import Image

from invoice_ai.domain.document import BBox, OcrWord
from invoice_ai.ocr.limits import OcrLimitError
from invoice_ai.ocr.preprocess import Gray
from invoice_ai.ocr.settings import TESSERACT_TIMEOUT_S, TesseractSettings, load_settings

PAGE_LAYOUT = "--oem 1 --psm 3"
"""Mise en page automatique : lignes et ordre de lecture."""
SPARSE_TEXT = "--oem 1 --psm 11"
"""Texte épars : le plus de texte possible, sans ordre."""
WORD_LIST = "--oem 1 --psm 6"
"""Un bloc de lignes : la page des mots à relire (`ocr.reread`)."""
_PYTESSERACT_TIMEOUT = "Tesseract process timeout"
"""Message exact de la `RuntimeError` levée par pytesseract quand `timeout` est dépassé."""
_Q_BEFORE_ZERO = re.compile(r"(?<=FAC|INV)Q(?=[O0])")
_O_BEFORE_DIGIT = re.compile(r"(?<=[A-Z0-9])O+(?=[0-9])")


class TesseractUnavailableError(RuntimeError):
    pass


def run_tesseract(
    image: Gray, settings: TesseractSettings | None = None, config: str = PAGE_LAYOUT
) -> dict[str, list[Any]]:
    settings = settings or load_settings()
    pytesseract.pytesseract.tesseract_cmd = settings.binary
    if settings.tessdata is not None:
        # Passé par l'environnement : `--tessdata-dir` casse sous Windows si le chemin a des espaces.
        os.environ["TESSDATA_PREFIX"] = str(settings.tessdata)
    # Un fil OpenMP par Tesseract : les pages tournent déjà en parallèle, et plusieurs Tesseract qui
    # prennent chacun tous les cœurs s'attendent en boucle (une page agrandie a dépassé 60 s en CI
    # sur 2 vCPU, contre 2 s seule). Recommandation de Tesseract pour le traitement en parallèle.
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    try:
        data: dict[str, list[Any]] = pytesseract.image_to_data(
            Image.fromarray(image),
            lang=settings.lang,
            config=config,
            output_type=pytesseract.Output.DICT,
            timeout=TESSERACT_TIMEOUT_S,
        )
    except pytesseract.TesseractNotFoundError as error:
        raise TesseractUnavailableError(
            f"Tesseract introuvable ({settings.binary}) : installe-le ou règle INVOICE_AI_TESSERACT."
        ) from error
    except RuntimeError as error:
        if str(error) != _PYTESSERACT_TIMEOUT:
            raise
        raise OcrLimitError(f"Tesseract a dépassé {TESSERACT_TIMEOUT_S} s sur une page") from error
    return data


def fix_o_zero(text: str) -> str:
    """Remplace « O » par « 0 » entre une majuscule ou un chiffre et un chiffre (`FACO3475`,
    `FACOO865`), et « Q » avant un zéro après « FAC » ou « INV » (`FACQ0277`) : ailleurs, « REQ0001 »
    ou « SQ03 » sont de vraies références.

    Le modèle de langue de Tesseract préfère une lettre après des lettres : il lit `INVO1451`,
    `FRO6005961230` ou `GBO7VTEQ…` dans les identifiants. Mesuré sur 60 scans synthétiques, c'est
    l'essentiel des numéros de facture, n° TVA et IBAN manqués. Un vrai « O » suivi d'un chiffre
    (`PO12`) serait changé à tort ; la validation des identifiants en aval (sommes de contrôle)
    reste le garde-fou.
    """
    text = _Q_BEFORE_ZERO.sub("0", text)
    return _O_BEFORE_DIGIT.sub(lambda found: "0" * len(found.group()), text)


def words_from_data(data: dict[str, list[Any]]) -> tuple[OcrWord, ...]:
    """Mots non vides de confiance connue, texte passé par `fix_o_zero`, confiance ramenée à 0..1.

    Le numéro de ligne suit l'ordre d'apparition des triplets (block, par, line) de Tesseract,
    qui est son ordre de lecture.
    """
    line_ids: dict[tuple[int, int, int], int] = {}
    words: list[OcrWord] = []
    for i, raw_text in enumerate(data["text"]):
        text = fix_o_zero(str(raw_text).strip())
        confidence = float(data["conf"][i])
        if not text or confidence < 0:
            continue
        key = (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i]))
        line = line_ids.setdefault(key, len(line_ids))
        bbox = BBox(
            left=int(data["left"][i]),
            top=int(data["top"][i]),
            width=max(1, int(data["width"][i])),
            height=max(1, int(data["height"][i])),
        )
        words.append(OcrWord(text=text, confidence=confidence / 100, bbox=bbox, line=line))
    return tuple(words)
