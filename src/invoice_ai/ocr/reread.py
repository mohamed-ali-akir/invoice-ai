"""Mots douteux relus sur leur image agrandie.

Tesseract doute souvent d'un n° de facture qu'il lit juste : le mot est petit, seul ou grené. Les
mots douteux qui portent un chiffre sont recadrés sur les deux versions de la page (redressée, puis
débruitée), mis à la même hauteur et relus d'un seul appel, un par ligne. Un mot relu à l'identique
sur ses deux images est confirmé ; sinon il reste douteux et un humain regarde.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace

import cv2
import numpy as np

from invoice_ai.domain.document import BBox, OcrWord
from invoice_ai.domain.grounding import OCR_THRESHOLD
from invoice_ai.ocr.merge import cells, well_formed
from invoice_ai.ocr.preprocess import Gray

CONFIRMED = 0.8
"""Confiance d'un mot lu trois fois pareil."""
ROW = 64
"""Hauteur d'un mot relu, en pixels : l'encre y fait une quarantaine de pixels, la taille que
Tesseract lit le mieux."""
PAD = 24
MAX_WIDTH = 30 * ROW
"""Largeur maximale d'un mot relu : la page des mots reste bornée, même face à un trait lu comme un
mot. Un vrai mot n'en approche pas."""
MAX_DOUBTS = 60
"""Au-delà, la page est illisible : la relire mot à mot coûterait plus que la lecture entière."""

Reader = Callable[[Gray], Sequence[OcrWord]]


def _crop(image: Gray, box: BBox) -> Gray:
    margin = max(3, box.height // 3)
    crop = image[
        max(0, box.top - margin) : box.top + box.height + margin,
        max(0, box.left - margin) : box.left + box.width + margin,
    ]
    width = min(MAX_WIDTH, max(1, round(crop.shape[1] * ROW / crop.shape[0])))
    return np.asarray(cv2.resize(crop, (width, ROW), interpolation=cv2.INTER_CUBIC), dtype=np.uint8)


def _sheet(crops: Sequence[Gray]) -> Gray:
    """Les mots recadrés sur une page blanche, un par ligne."""
    width = max(crop.shape[1] for crop in crops) + 2 * PAD
    sheet = np.full((PAD + (ROW + PAD) * len(crops), width), 255, np.uint8)
    for i, crop in enumerate(crops):
        top = PAD + i * (ROW + PAD)
        sheet[top : top + ROW, PAD : PAD + crop.shape[1]] = crop
    return sheet


def _rows(words: Sequence[OcrWord], count: int) -> list[str]:
    """Texte lu sur chaque ligne de la page de mots."""
    rows: list[list[OcrWord]] = [[] for _ in range(count)]
    for word in words:
        middle = word.bbox.top + word.bbox.height / 2
        row = int((middle - PAD / 2) // (ROW + PAD))
        if 0 <= row < count:
            rows[row].append(word)
    return ["".join(w.text for w in sorted(row, key=lambda w: w.bbox.left)) for row in rows]


def confirm(words: Sequence[OcrWord], images: Sequence[Gray], read: Reader) -> tuple[OcrWord, ...]:
    """Mots de la page, ceux que chaque image redonne à l'identique passant à `CONFIRMED`."""
    checkable = {i for cell in cells(words) for i in well_formed(cell)}
    doubts = [i for i, w in enumerate(words) if w.confidence < OCR_THRESHOLD and id(w) in checkable]
    if not doubts or len(doubts) > MAX_DOUBTS:
        return tuple(words)
    crops = [_crop(image, words[i].bbox) for i in doubts for image in images]
    texts = _rows(read(_sheet(crops)), len(crops))
    checked = list(words)
    for k, i in enumerate(doubts):
        again = texts[k * len(images) : (k + 1) * len(images)]
        if all(text == words[i].text for text in again):
            checked[i] = replace(words[i], confidence=CONFIRMED)
    return tuple(checked)
