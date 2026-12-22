"""Point d'entrée : un fichier (PDF, PNG, JPG, TIFF) devient un `OcrDocument`.

PDF : chaque page est lue à sa façon. Page à couche texte : lecture directe ; Tesseract ne relit la
page rendue que si elle porte un IBAN ou un n° de TVA, pour vérifier qu'il est bien dessiné
(`ocr.crosscheck`). Page scannée ou image : rastérisation, prétraitement, deux lectures de
Tesseract réunies (`ocr.merge`), mots douteux relus (`ocr.reread`), identifiants contrôlés par leur
clé (`ocr.checksum`). Les limites de `ocr.limits` sont vérifiées avant tout rendu : un dépassement
lève `OcrLimitError`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageSequence

from invoice_ai.domain.document import OcrDocument, OcrPage, OcrWord
from invoice_ai.ocr.checksum import check_identifiers
from invoice_ai.ocr.crosscheck import darken_ink, identifiers, unread
from invoice_ai.ocr.limits import OcrLimitError, check_frame_count, check_image_size
from invoice_ai.ocr.merge import merge
from invoice_ai.ocr.pdf import check_limits, read_pages
from invoice_ai.ocr.preprocess import Gray, PreprocessOptions, prepare, to_gray
from invoice_ai.ocr.reread import confirm
from invoice_ai.ocr.settings import TesseractSettings
from invoice_ai.ocr.tesseract import (
    PAGE_LAYOUT,
    SPARSE_TEXT,
    WORD_LIST,
    run_tesseract,
    words_from_data,
)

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
        return _load_pdf(path, options, settings)
    if suffix in IMAGE_SUFFIXES:
        pages = [
            _ocr_page(number, image, options, settings)
            for number, image in enumerate(_image_pages(path), start=1)
        ]
        return LoadedDocument(
            OcrDocument(source=str(path), kind="ocr", pages=tuple(p for p, _ in pages)),
            tuple(image for _, image in pages),
        )
    raise ValueError(f"format non pris en charge : {path.suffix} ({path.name})")


def _load_pdf(
    path: Path, options: PreprocessOptions, settings: TesseractSettings | None
) -> LoadedDocument:
    pages: list[OcrPage] = []
    images: list[Image.Image] = []
    hidden: list[str] = []
    mismatch: list[str] = []
    scanned = False
    for read in read_pages(path):
        if read.layer is None:
            scanned = True
            page, image = _ocr_page(read.number, read.image, options, settings)
        else:
            page, image = read.layer, read.image
            hidden.extend(word.text for word in read.hidden)
            mismatch.extend(_unread_identifiers(page, image, settings))
        pages.append(page)
        images.append(image)
    document = OcrDocument(
        source=str(path),
        kind="ocr" if scanned else "text_layer",
        pages=tuple(pages),
        hidden_text=tuple(hidden),
        text_layer_mismatch=tuple(dict.fromkeys(mismatch)),
    )
    return LoadedDocument(document, tuple(images))


def _unread_identifiers(
    page: OcrPage, image: Image.Image, settings: TesseractSettings | None
) -> tuple[str, ...]:
    """Identifiants de la couche texte que Tesseract ne lit pas sur le rendu de la page."""
    found = identifiers(page.text)
    if not found:
        return ()
    words = words_from_data(run_tesseract(darken_ink(to_gray(image)), settings))
    return unread(found, " ".join(word.text for word in words))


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


def _ocr_page(
    number: int,
    image: Image.Image,
    options: PreprocessOptions,
    settings: TesseractSettings | None,
) -> tuple[OcrPage, Image.Image]:
    prepared = prepare(image, options)

    def read(picture: Gray, config: str) -> tuple[OcrWord, ...]:
        return words_from_data(run_tesseract(picture, settings, config))

    def read_again(picture: Gray, config: str) -> tuple[OcrWord, ...]:
        """Lecture de contrôle : trop longue, elle ne confirme rien, la première reste seule."""
        try:
            return read(picture, config)
        except OcrLimitError:
            return ()

    with ThreadPoolExecutor(1) as pool:
        sparse = pool.submit(read_again, prepared.ocr, SPARSE_TEXT)
        layout = read(prepared.ocr, PAGE_LAYOUT)
        merged = merge(layout, sparse.result())
    images = (prepared.display, prepared.ocr)
    words = confirm(merged, images, lambda sheet: read_again(sheet, WORD_LIST))
    words = check_identifiers(words)
    height, width = prepared.display.shape
    page = OcrPage(number=number, width=width, height=height, words=words)
    return page, Image.fromarray(prepared.display)
