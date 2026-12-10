"""PDF : lecture de la couche texte (sans OCR) et rastérisation des pages.

Les mots de la couche texte invisibles sur la page rendue sont écartés (`ocr.visibility`).
Les boîtes de la couche texte sont exprimées en pixels de la page rendue à `RENDER_DPI`, la même
résolution que les images renvoyées, pour que l'interface puisse surligner les mots sur l'image affichée.
PDFium n'est pas utilisable depuis plusieurs fils à la fois : tout accès passe par `_PDFIUM_LOCK`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image

from invoice_ai.domain.document import BBox, OcrPage, OcrWord
from invoice_ai.ocr.layout import assign_lines
from invoice_ai.ocr.limits import check_image_size, check_page_count, check_page_size
from invoice_ai.ocr.preprocess import to_gray
from invoice_ai.ocr.visibility import split_visible

RENDER_DPI = 200
"""Résolution des images de page et des boîtes de la couche texte."""
SCAN_DPI = 300
"""Résolution de rastérisation d'un PDF scanné avant OCR."""
MIN_TEXT_CHARS = 20
"""En dessous, la page est traitée comme scannée (couche texte absente ou résiduelle)."""

CharBox = tuple[float, float, float, float]
_PDFIUM_LOCK = threading.Lock()


def render_page(page: pdfium.PdfPage, dpi: int) -> Image.Image:
    image: Image.Image = page.render(scale=dpi / 72).to_pil()
    return image.convert("RGB")


def has_text_layer(path: Path) -> bool:
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(path))
        try:
            for page in pdf:
                text = page.get_textpage().get_text_range()
                if len("".join(text.split())) >= MIN_TEXT_CHARS:
                    return True
            return False
        finally:
            pdf.close()


def check_limits(path: Path) -> None:
    """Nombre et taille des pages lus dans les métadonnées, sans rien rendre."""
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(path))
        try:
            check_page_count(len(pdf))
            for index in range(len(pdf)):
                check_page_size(index + 1, *pdf.get_page_size(index))
        finally:
            pdf.close()


def rasterize(path: Path, dpi: int) -> list[Image.Image]:
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(path))
        try:
            for index in range(len(pdf)):
                width, height = pdf.get_page_size(index)
                check_image_size(round(width * dpi / 72), round(height * dpi / 72))
            return [render_page(page, dpi) for page in pdf]
        finally:
            pdf.close()


@dataclass(frozen=True)
class TextLayer:
    """Pages lues dans la couche texte (mots visibles seulement), leurs images rendues à
    `RENDER_DPI`, et les mots écartés car invisibles sur ces images."""

    pages: tuple[OcrPage, ...]
    images: tuple[Image.Image, ...]
    hidden: tuple[OcrWord, ...]


def read_text_layer(path: Path) -> TextLayer:
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(path))
        try:
            pages: list[OcrPage] = []
            images: list[Image.Image] = []
            hidden: list[OcrWord] = []
            for number, page in enumerate(pdf, start=1):
                image = render_page(page, RENDER_DPI)
                visible, invisible = split_visible(text_layer_page(page, number), to_gray(image))
                pages.append(visible)
                images.append(image)
                hidden.extend(invisible)
            return TextLayer(tuple(pages), tuple(images), tuple(hidden))
        finally:
            pdf.close()


def _words_from_chars(text: str, boxes: list[CharBox]) -> list[tuple[str, CharBox]]:
    """Coupe la suite de caractères en mots sur les blancs ; boîte d'un mot = union des caractères."""
    words: list[tuple[str, CharBox]] = []
    chars: list[str] = []
    left = bottom = float("inf")
    right = top = float("-inf")
    for char, (c_left, c_bottom, c_right, c_top) in [
        *zip(text, boxes, strict=True),
        (" ", (0, 0, 0, 0)),
    ]:
        if char.isspace() or char == "\x00":
            if chars:
                words.append(("".join(chars), (left, bottom, right, top)))
            chars = []
            left = bottom = float("inf")
            right = top = float("-inf")
            continue
        chars.append(char)
        left, bottom = min(left, c_left), min(bottom, c_bottom)
        right, top = max(right, c_right), max(top, c_top)
    return words


def text_layer_page(page: pdfium.PdfPage, number: int, dpi: int = RENDER_DPI) -> OcrPage:
    """Mots de la couche texte, confiance 1, boîtes en pixels de la page rendue à `dpi`."""
    scale = dpi / 72
    page_width, page_height = page.get_size()
    textpage = page.get_textpage()
    count = textpage.count_chars()
    text = textpage.get_text_range(0, count)
    boxes = [textpage.get_charbox(i) for i in range(count)]
    raw = _words_from_chars(text, boxes)

    bboxes = [
        BBox(
            left=round(left * scale),
            top=round((page_height - top) * scale),
            width=max(1, round((right - left) * scale)),
            height=max(1, round((top - bottom) * scale)),
        )
        for _, (left, bottom, right, top) in raw
    ]
    lines = assign_lines(bboxes)
    words = tuple(
        OcrWord(text=word, confidence=1.0, bbox=bbox, line=line)
        for (word, _), bbox, line in zip(raw, bboxes, lines, strict=True)
    )
    return OcrPage(
        number=number,
        width=round(page_width * scale),
        height=round(page_height * scale),
        words=words,
    )
