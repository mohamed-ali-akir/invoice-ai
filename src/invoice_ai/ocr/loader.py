"""Point d'entrée : un fichier (PDF, PNG, JPG, TIFF) devient un `OcrDocument`.

PDF avec couche texte : lecture directe, sans Tesseract. PDF scanné ou image : rastérisation,
prétraitement, puis Tesseract.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageSequence

from invoice_ai.domain.document import OcrDocument, OcrPage
from invoice_ai.ocr.pdf import SCAN_DPI, has_text_layer, rasterize, read_text_layer
from invoice_ai.ocr.preprocess import PreprocessOptions, prepare
from invoice_ai.ocr.settings import TesseractSettings
from invoice_ai.ocr.tesseract import run_tesseract, words_from_data

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}


@dataclass(frozen=True)
class LoadedDocument:
    """Le document lu et, pour chaque page, l'image dans le repère de ses boîtes."""

    document: OcrDocument
    images: tuple[Image.Image, ...]


def load_document(
    path: Path | str,
    options: PreprocessOptions | None = None,
    settings: TesseractSettings | None = None,
) -> OcrDocument:
    return load_document_with_images(path, options, settings).document


def load_document_with_images(
    path: Path | str,
    options: PreprocessOptions | None = None,
    settings: TesseractSettings | None = None,
) -> LoadedDocument:
    path = Path(path)
    options = options or PreprocessOptions()
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        if has_text_layer(path):
            return _load_text_layer(path)
        pages = rasterize(path, SCAN_DPI)
    elif suffix in IMAGE_SUFFIXES:
        pages = _image_pages(path)
    else:
        raise ValueError(f"format non pris en charge : {path.suffix} ({path.name})")
    return _ocr_pages(str(path), pages, options, settings)


def _load_text_layer(path: Path) -> LoadedDocument:
    pages, images = read_text_layer(path)
    document = OcrDocument(source=str(path), kind="text_layer", pages=tuple(pages))
    return LoadedDocument(document, tuple(images))


def _image_pages(path: Path) -> list[Image.Image]:
    with Image.open(path) as image:
        return [frame.convert("RGB") for frame in ImageSequence.Iterator(image)]


def _ocr_pages(
    source: str,
    pages: list[Image.Image],
    options: PreprocessOptions,
    settings: TesseractSettings | None,
) -> LoadedDocument:
    result: list[OcrPage] = []
    images: list[Image.Image] = []
    for number, image in enumerate(pages, start=1):
        prepared = prepare(image, options)
        words = words_from_data(run_tesseract(prepared.ocr, settings))
        height, width = prepared.display.shape
        result.append(OcrPage(number=number, width=width, height=height, words=words))
        images.append(Image.fromarray(prepared.display))
    return LoadedDocument(
        OcrDocument(source=source, kind="ocr", pages=tuple(result)), tuple(images)
    )
