"""Transforme un PDF propre en « scan » réaliste : rotation, bruit, flou, contraste, JPEG."""

from __future__ import annotations

import io
import random
from pathlib import Path

import numpy as np
import pypdfium2 as pdfium
from PIL import Image, ImageEnhance, ImageFilter


def rasterize_first_page(pdf_path: Path, dpi: int) -> Image.Image:
    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        page = pdf[0]
        image: Image.Image = page.render(scale=dpi / 72).to_pil()
    finally:
        pdf.close()
    return image.convert("L")


def degrade(
    pdf_path: Path, out_path: Path, rng: random.Random, severity: float
) -> dict[str, float]:
    """Écrit un scan dégradé ; `severity` va de 0 (propre) à 1 (très abîmé).

    Renvoie les paramètres appliqués, pour les garder dans la vérité terrain.
    """
    dpi = int(rng.choice([150, 200, 200, 300]) if severity < 0.7 else rng.choice([120, 150]))
    image = rasterize_first_page(pdf_path, dpi)

    angle = rng.uniform(-3.0, 3.0) * severity
    image = image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)

    image = ImageEnhance.Contrast(image).enhance(1.0 - 0.45 * severity)
    image = ImageEnhance.Brightness(image).enhance(1.0 - 0.1 * severity)

    array = np.asarray(image, dtype=np.int16)
    np_rng = np.random.default_rng(rng.randint(0, 2**31))
    noise = np_rng.normal(0, 18 * severity, array.shape)
    array = np.clip(array + noise, 0, 255).astype(np.uint8)
    image = Image.fromarray(array)

    blur = 0.9 * severity * rng.uniform(0.5, 1.0)
    if blur > 0.05:
        image = image.filter(ImageFilter.GaussianBlur(radius=blur))

    quality = int(85 - 45 * severity)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    buffer.seek(0)
    Image.open(buffer).save(out_path)
    return {"dpi": dpi, "angle": round(angle, 2), "blur": round(blur, 2), "jpeg_quality": quality}
