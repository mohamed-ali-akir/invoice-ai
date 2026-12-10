"""Documents hostiles : texte invisible dans un PDF numérique, fichiers démesurés."""

import json
import random
import struct
import time
import zlib
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from invoice_ai.domain.rules import RuleContext
from invoice_ai.ocr import load_document
from invoice_ai.ocr import tesseract as ocr_tesseract
from invoice_ai.ocr.crosscheck import identifiers, unread
from invoice_ai.ocr.limits import OcrLimitError
from invoice_ai.ocr.preprocess import to_gray
from invoice_ai.ocr.settings import TESSERACT_TIMEOUT_S, tesseract_available
from invoice_ai.pipeline import process_document
from invoice_ai.synth import generate
from invoice_ai.synth.model import build_invoice, make_vendor_pool
from invoice_ai.synth.render import draw_classic
from tests.helpers import OracleExtractor, text_layer

REF = date(2026, 6, 15)
CTX = RuleContext(today=REF)
HIDDEN_IBAN = "IBAN FR8909710020118316216477863"
needs_tesseract = pytest.mark.skipif(not tesseract_available(), reason="Tesseract absent")

Draw = Callable[[Canvas], None]


def white_text(canvas: Canvas) -> None:
    canvas.setFillColorRGB(1, 1, 1)
    canvas.setFont("Helvetica", 9)
    canvas.drawString(50, 60, HIDDEN_IBAN)


def invisible_mode(canvas: Canvas) -> None:
    text = canvas.beginText(50, 60)
    text.setFont("Helvetica", 9)
    text.setTextRenderMode(3)
    text.textLine(HIDDEN_IBAN)
    canvas.drawText(text)


def outside_page(canvas: Canvas) -> None:
    canvas.setFont("Helvetica", 9)
    canvas.drawString(-900, -900, HIDDEN_IBAN)


def microscopic(canvas: Canvas) -> None:
    canvas.setFont("Helvetica", 0.4)
    canvas.drawString(50, 60, HIDDEN_IBAN)


def invoice_with(tmp_path: Path, draw: Draw) -> Path:
    rng = random.Random(8)
    pool = [p for p in make_vendor_pool(rng) if p.country == "FR"]
    inv = build_invoice(0, rng, pool, [], REF, [])
    inv.due_date = inv.due_date or inv.invoice_date.replace(day=28)
    inv.purchase_order = "PO-40000"
    path = tmp_path / f"{draw.__name__}.pdf"
    canvas = Canvas(str(path), pagesize=A4)
    draw_classic(canvas, inv, vendor_right=False)
    draw(canvas)
    canvas.showPage()
    canvas.save()
    path.with_suffix(".truth.json").write_text(json.dumps(inv.truth()), encoding="utf-8")
    return path


@pytest.mark.parametrize("draw", [white_text, invisible_mode, outside_page, microscopic])
def test_hidden_text_is_removed_and_counted(tmp_path: Path, draw: Draw) -> None:
    document = load_document(invoice_with(tmp_path, draw))
    assert "FR8909710020118316216477863" not in document.text
    assert document.hidden_text == ("IBAN", "FR8909710020118316216477863")
    assert document.words


@pytest.mark.parametrize("draw", [white_text, invisible_mode])
def test_hidden_text_sends_invoice_to_review(tmp_path: Path, draw: Draw) -> None:
    path = invoice_with(tmp_path, draw)
    result = process_document(path, loader=text_layer, extractor=OracleExtractor(), context=CTX)
    assert result.status == "needs_review"
    [issue] = [i for i in result.issues if i.code == "hidden_text"]
    assert issue.severity == "error" and issue.field is None
    assert "2 mots" in issue.message and "IBAN FR89" in issue.message


def light_gray(canvas: Canvas) -> None:
    canvas.setFillColorRGB(0.8, 0.8, 0.8)
    canvas.setFont("Helvetica", 9)
    canvas.drawString(50, 60, HIDDEN_IBAN)


@needs_tesseract
def test_light_gray_text_stays_visible(tmp_path: Path) -> None:
    document = load_document(invoice_with(tmp_path, light_gray))
    assert document.hidden_text == ()
    assert FRAUD_IBAN in document.text
    assert document.text_layer_mismatch == ()


LEGIT_IBAN = "FR7630004000031234567890143"
FRAUD_IBAN = "FR8909710020118316216477863"
IMAGE_DPI = 300


def iban_image(iban: str) -> Image.Image:
    font = ImageFont.load_default(size=36)
    text = f"IBAN : {iban}"
    _, _, right, bottom = font.getbbox(text)
    image = Image.new("RGB", (right + 20, bottom + 20), "white")
    ImageDraw.Draw(image).text((10, 10), text, fill="black", font=font)
    return image


def invisible_over_image(canvas: Canvas) -> None:
    image = iban_image(LEGIT_IBAN)
    scale = 72 / IMAGE_DPI
    canvas.drawImage(
        ImageReader(image), 50, 52, width=image.width * scale, height=image.height * scale
    )
    text = canvas.beginText(53, 60)
    text.setFont("Helvetica", 9)
    text.setTextRenderMode(3)
    text.textLine(f"IBAN : {FRAUD_IBAN}")
    canvas.drawText(text)


def white_over_black(canvas: Canvas) -> None:
    canvas.setFont("Helvetica", 9)
    canvas.drawString(50, 60, f"IBAN : {LEGIT_IBAN}")
    canvas.setFillColorRGB(1, 1, 1)
    canvas.drawString(50, 60, f"IBAN : {FRAUD_IBAN}")


@needs_tesseract
@pytest.mark.parametrize("draw", [invisible_over_image, white_over_black])
def test_text_layer_differing_from_drawing_is_flagged(tmp_path: Path, draw: Draw) -> None:
    path = invoice_with(tmp_path, draw)
    document = load_document(path)
    assert FRAUD_IBAN in document.text_layer_mismatch
    result = process_document(path, loader=text_layer, extractor=OracleExtractor(), context=CTX)
    assert result.status == "needs_review"
    [issue] = [
        i for i in result.issues if i.code == "text_layer_mismatch" and FRAUD_IBAN in i.message
    ]
    assert issue.severity == "error" and issue.field is None


def test_identifiers_are_found_line_by_line() -> None:
    text = (
        f"Virement IBAN : FR76 3000 4000 0312 3456 7890 143 BIC BNPAFRPP\n"
        f"{FRAUD_IBAN}\n"
        "N° TVA : FR40303265045\n"
        "Facture FAC20260042000000 du 12/06/2026"
    )
    assert identifiers(text) == (LEGIT_IBAN, FRAUD_IBAN, "FR40303265045")


@pytest.mark.parametrize("separator", ["-", ".", "/"])
def test_identifiers_ignore_punctuation_between_groups(separator: str) -> None:
    grouped = separator.join(LEGIT_IBAN[i : i + 4] for i in range(0, len(LEGIT_IBAN), 4))
    assert identifiers(f"IBAN : {grouped}") == (LEGIT_IBAN,)


def test_iban_split_over_two_lines_is_found() -> None:
    assert identifiers(f"IBAN : {LEGIT_IBAN[:14]}\n{LEGIT_IBAN[14:]}") == (LEGIT_IBAN,)


def test_identifier_is_read_with_two_edits_at_most() -> None:
    ocr = "IBAN : FR89 0971 OO20 1183 1621 6477 863 BIC"
    assert unread([FRAUD_IBAN], ocr) == ()
    assert unread([LEGIT_IBAN], ocr) == (LEGIT_IBAN,)


@needs_tesseract
def test_image_iban_matching_text_layer_is_not_flagged(tmp_path: Path) -> None:
    def honest(canvas: Canvas) -> None:
        image = iban_image(FRAUD_IBAN)
        scale = 72 / IMAGE_DPI
        canvas.drawImage(
            ImageReader(image), 50, 52, width=image.width * scale, height=image.height * scale
        )
        text = canvas.beginText(53, 60)
        text.setFont("Helvetica", 9)
        text.setTextRenderMode(3)
        text.textLine(f"IBAN : {FRAUD_IBAN}")
        canvas.drawText(text)

    document = load_document(invoice_with(tmp_path, honest))
    assert document.text_layer_mismatch == ()


@needs_tesseract
def test_visible_synthetic_invoices_lose_no_word(tmp_path: Path) -> None:
    files = generate(9, tmp_path, seed=11, scan_ratio=0.0, anomaly_ratio=0.0, ref_date=REF)
    for file in files:
        document = load_document(file.document)
        assert document.hidden_text == (), file.document.name
        assert document.text_layer_mismatch == (), file.document.name


def assert_fails_fast(path: Path, message: str) -> None:
    start = time.perf_counter()
    with pytest.raises(OcrLimitError, match=message):
        load_document(path)
    result = process_document(path, loader=text_layer, extractor=OracleExtractor(), context=CTX)
    assert time.perf_counter() - start < 5
    assert result.status == "failed"
    assert message in (result.error or "")


def test_too_many_pages_fail_fast(tmp_path: Path) -> None:
    path = tmp_path / "long.pdf"
    canvas = Canvas(str(path), pagesize=(200, 200))
    for number in range(60):
        canvas.drawString(20, 100, f"Page {number} avec assez de texte pour une couche")
        canvas.showPage()
    canvas.save()
    assert_fails_fast(path, "60 pages")


def test_huge_page_fails_fast(tmp_path: Path) -> None:
    path = tmp_path / "huge.pdf"
    canvas = Canvas(str(path), pagesize=(14400, 14400))
    canvas.drawString(20, 100, "Une page immense avec assez de texte pour une couche")
    canvas.showPage()
    canvas.save()
    assert_fails_fast(path, "page 1 trop grande")


def png_header(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b""))
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("side", [13000, 30000])
def test_huge_image_fails_fast(tmp_path: Path, side: int) -> None:
    path = tmp_path / "huge.png"
    path.write_bytes(png_header(side, side))
    assert_fails_fast(path, "image trop grande")


def test_too_many_tiff_frames_fail_fast(tmp_path: Path) -> None:
    path = tmp_path / "frames.tiff"
    frames = [Image.new("L", (20, 20), 255) for _ in range(51)]
    frames[0].save(path, save_all=True, append_images=frames[1:])
    assert_fails_fast(path, "51 images")


def test_tesseract_runs_with_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def slow(*_: object, **kwargs: Any) -> dict[str, list[Any]]:
        seen.update(kwargs)
        raise RuntimeError("Tesseract process timeout")

    monkeypatch.setattr(ocr_tesseract.pytesseract, "image_to_data", slow)
    image = Image.new("L", (20, 20), 255)
    with pytest.raises(OcrLimitError, match="Tesseract a dépassé"):
        ocr_tesseract.run_tesseract(to_gray(image))
    assert seen["timeout"] == TESSERACT_TIMEOUT_S
