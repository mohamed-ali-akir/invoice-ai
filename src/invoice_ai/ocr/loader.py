"""Point d'entrée : un fichier (PDF, PNG, JPG, TIFF) devient un `OcrDocument`.

PDF avec couche texte : lecture directe, sans Tesseract. PDF scanné ou image : rastérisation,
prétraitement, puis Tesseract. Les limites de `ocr.limits` sont vérifiées avant tout rendu : un
dépassement lève `OcrLimitError`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageSequence

from invoice_ai.domain.document import OcrDocument, OcrPage
from invoice_ai.ocr.limits import OcrLimitError, check_frame_count, check_image_size
from invoice_ai.ocr.pdf import SCAN_DPI, check_limits, has_text_layer, rasterize, read_text_layer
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
        check_limits(path)
        if has_text_layer(path):
            return _load_text_layer(path)
        pages = rasterize(path, SCAN_DPI)
    elif suffix in IMAGE_SUFFIXES:
        pages = _image_pages(path)
    else:
        raise ValueError(f"format non pris en charge : {path.suffix} ({path.name})")
    return _ocr_pages(str(path), pages, options, settings)


def _load_text_layer(path: Path) -> LoadedDocument:
    layer = read_text_layer(path)
    document = OcrDocument(
        source=str(path),
        kind="text_layer",
        pages=layer.pages,
        hidden_text=tuple(word.text for word in layer.hidden),
    )
    return LoadedDocument(document, layer.images)


def _image_pages(path: Path) -> list[Image.Image]:
    """Images du fichier, tailles et nombre d'images vérifiés avant tout décodage."""
    try:
        image = Image.open(path)
    except Image.DecompressionBombError as error:
        raise OcrLimitError(f"image trop grande : {error}") from error
    with image:
        check_frame_count(getattr(image, "n_frames", 1))
        pages = []
        for frame in ImageSequence.Iterator(image):
            check_image_size(*frame.size)
            pages.append(frame.convert("RGB"))
        return pages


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
