"""Fond inégal (éclairage rasant, tache) : aplani et agrandi avant Tesseract ; fond uniforme intact."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from invoice_ai.ocr import loader
from invoice_ai.ocr.preprocess import (
    RELIT_WIDTH,
    PreprocessOptions,
    enlarge,
    flatten,
    prepare,
    uneven,
)
from invoice_ai.ocr.settings import MAX_IMAGE_PIXELS, tesseract_available

ROOT = Path(__file__).resolve().parents[1]


def page(width: int = 1100, height: int = 500, shade: bool = True) -> np.ndarray:
    image = Image.new("L", (width, height), 250)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=22)
    draw.text((40, 60), "Facture F-2026-0417", fill=20, font=font)
    draw.text((40, 120), "IBAN FR76 3000 6000 0112 3456 7890 189", fill=20, font=font)
    draw.text((40, 180), "Total TTC 1 234,56 EUR", fill=20, font=font)
    gray = np.asarray(image, dtype=np.float64)
    if shade:
        # Éclairage rasant : la page s'assombrit de gauche à droite jusqu'à un gris proche de l'encre.
        ramp = np.linspace(1.0, 0.42, width)[None, :]
        gray = gray * ramp
    return np.clip(gray, 0, 255).astype(np.uint8)


def test_uniform_background_is_left_untouched() -> None:
    plain = page(shade=False)
    assert not uneven(plain)
    prepared = prepare(Image.fromarray(plain), PreprocessOptions(deskew=False, denoise=False))
    assert np.array_equal(prepared.ocr, plain)


def test_uneven_background_is_flattened_and_enlarged() -> None:
    shaded = page()
    assert uneven(shaded)
    flat = flatten(shaded)
    assert np.percentile(flat[:, -200:], 50) > 235  # le fond sombre redevient blanc
    assert flat[100:220, 300:500].min() < 120  # l'encre du milieu de page reste noire
    prepared = prepare(Image.fromarray(shaded), PreprocessOptions(deskew=False, denoise=False))
    assert prepared.ocr.shape[1] == RELIT_WIDTH == prepared.display.shape[1]


def test_enlarge_never_shrinks() -> None:
    wide = np.full((10, 3000), 255, dtype=np.uint8)
    assert enlarge(wide) is wide


def test_enlarge_never_exceeds_the_pixel_limit() -> None:
    """Relecture : 500 × 80 000 px (sous la limite) aurait fait ~1 G px une fois agrandie."""
    tall = np.full((80_000, 500), 255, dtype=np.uint8)
    out = enlarge(tall)
    assert out.shape[0] * out.shape[1] <= MAX_IMAGE_PIXELS
    assert out.shape[1] < RELIT_WIDTH


def test_tiny_image_is_never_relit() -> None:
    noise = np.random.default_rng(0).integers(0, 256, (40, 40), dtype=np.uint8)
    options = PreprocessOptions(deskew=False, denoise=False)
    assert prepare(Image.fromarray(noise), options).ocr.shape == (40, 40)


def test_relight_option_off_keeps_the_old_path() -> None:
    shaded = page()
    options = PreprocessOptions(deskew=False, denoise=False, relight=False)
    assert np.array_equal(prepare(Image.fromarray(shaded), options).ocr, shaded)


def _script(name: str) -> ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not tesseract_available(), reason="Tesseract absent")
def test_degraded_scans_of_the_grid_lot_are_read_better_once_relit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Banc : scans dégradés comme ceux de la grille (éclairage, taches, 110–160 DPI). Une seule
    lecture : sans le fond aplani et l'agrandissement, 33 champs sur 44 ; avec, 43 (graine 5,
    24 documents). La seconde lecture (`ocr.merge`) n'en perd aucun."""
    lot, measure_ocr = _script("lot_grille"), _script("measure_ocr")
    lot.write_lot(5, 24, tmp_path)

    def found(relight: bool) -> int:
        scans = measure_ocr.measure(tmp_path, PreprocessOptions(relight=relight), only_scans=True)
        return sum(scans["scan"][f][0] for f in measure_ocr.FIELDS)

    whole = found(True)
    monkeypatch.setattr(loader, "merge", lambda first, _: first)
    monkeypatch.setattr(loader, "confirm", lambda words, *_: words)
    monkeypatch.setattr(loader, "check_identifiers", lambda words: words)
    before, after = found(False), found(True)
    assert after >= 40 and after - before >= 6 and whole >= after, (before, after, whole)
