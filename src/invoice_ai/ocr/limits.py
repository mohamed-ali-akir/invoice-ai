"""Limites contre les documents hostiles, vérifiées sur les métadonnées avant tout rendu ou OCR."""

from __future__ import annotations

from invoice_ai.ocr.settings import MAX_IMAGE_PIXELS, MAX_PAGE_POINTS, MAX_PAGES, MAX_TIFF_FRAMES


class OcrLimitError(ValueError):
    """Le document dépasse une limite de taille ou de durée : il n'est pas lu."""


def check_page_count(count: int) -> None:
    if count > MAX_PAGES:
        raise OcrLimitError(f"document trop long : {count} pages (maximum {MAX_PAGES})")


def check_page_size(number: int, width: float, height: float) -> None:
    if max(width, height) > MAX_PAGE_POINTS:
        raise OcrLimitError(
            f"page {number} trop grande : {width:.0f} × {height:.0f} pt "
            f"(maximum {MAX_PAGE_POINTS} pt par côté)"
        )


def check_image_size(width: int, height: int) -> None:
    if width * height > MAX_IMAGE_PIXELS:
        raise OcrLimitError(
            f"image trop grande : {width} × {height} px "
            f"(maximum {MAX_IMAGE_PIXELS // 1_000_000} millions de pixels)"
        )


def check_frame_count(count: int) -> None:
    if count > MAX_TIFF_FRAMES:
        raise OcrLimitError(f"TIFF trop long : {count} images (maximum {MAX_TIFF_FRAMES})")
