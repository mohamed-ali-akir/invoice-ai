"""Texte invisible d'un PDF numérique : un mot de la couche texte n'est gardé que s'il se voit
sur la page rendue.

Un PDF peut porter du texte que l'œil ne voit pas (blanc sur blanc, mode de rendu 3, hors de la
page, police microscopique) mais que la couche texte livre avec une confiance de 1 : un IBAN
frauduleux caché ainsi serait ancré et approuvé. Le rendu de la page fait foi.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from invoice_ai.domain.document import BBox, OcrPage, OcrWord
from invoice_ai.ocr.preprocess import Gray

MIN_GLYPH_PX = 4
"""Hauteur minimale d'un mot, en pixels de la page rendue (1,4 pt à 200 DPI)."""
MIN_INSIDE_RATIO = 0.5
"""Part minimale de la boîte d'un mot qui doit tomber dans la page."""
INK_CONTRAST = 24
"""Écart de gris au fond (0..255) à partir duquel un pixel compte comme de l'encre. Un gris
clair lisible (#CCCCCC sur blanc, écart 51) reste visible ; le blanc sur blanc (écart 0) non."""
MIN_INK_RATIO = 0.02
"""Part minimale de pixels d'encre dans la boîte élargie d'un mot visible."""
MARGIN_PX = 3
"""Marge ajoutée autour de la boîte pour mesurer l'encre : la boîte serrée d'un tiret est toute
noire, sans fond auquel comparer."""


def split_visible(page: OcrPage, gray: Gray) -> tuple[OcrPage, tuple[OcrWord, ...]]:
    """La page réduite à ses mots visibles sur `gray` (même repère que les boîtes), et les mots
    écartés, dans l'ordre reçu."""
    visible: list[OcrWord] = []
    hidden: list[OcrWord] = []
    for word in page.words:
        (visible if is_visible(word, gray) else hidden).append(word)
    return replace(page, words=tuple(visible)), tuple(hidden)


def is_visible(word: OcrWord, gray: Gray) -> bool:
    box = word.bbox
    if is_microscopic(word):
        return False
    if _crop_inside(box, gray).size < MIN_INSIDE_RATIO * box.width * box.height:
        return False
    return _ink_ratio(_crop_inside(box, gray, MARGIN_PX)) >= MIN_INK_RATIO


def is_microscopic(word: OcrWord) -> bool:
    """Mot à lettres ou chiffres moins haut que `MIN_GLYPH_PX`.

    La boîte suit le dessin exact des glyphes : un tiret ou un point seul est bas à toute taille
    de police, et ne porte de toute façon aucune valeur à extraire.
    """
    return word.bbox.height < MIN_GLYPH_PX and any(char.isalnum() for char in word.text)


def _crop_inside(box: BBox, gray: Gray, margin: int = 0) -> Gray:
    height, width = gray.shape
    left, top = max(0, box.left - margin), max(0, box.top - margin)
    right = min(width, box.left + box.width + margin)
    bottom = min(height, box.top + box.height + margin)
    if right <= left or bottom <= top:
        return gray[:0, :0]
    return gray[top:bottom, left:right]


def _ink_ratio(crop: Gray) -> float:
    background = float(np.median(crop))
    contrast = np.abs(crop.astype(np.int16) - background)
    return float(np.mean(contrast > INK_CONTRAST))
