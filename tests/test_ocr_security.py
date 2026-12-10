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
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

from invoice_ai.domain.rules import RuleContext
from invoice_ai.ocr import load_document
from invoice_ai.ocr import tesseract as ocr_tesseract
from invoice_ai.ocr.limits import OcrLimitError
from invoice_ai.ocr.preprocess import to_gray
from invoice_ai.ocr.settings import TESSERACT_TIMEOUT_S
from invoice_ai.pipeline import process_document
from invoice_ai.synth import generate
from invoice_ai.synth.model import build_invoice, make_vendor_pool
from invoice_ai.synth.render import draw_classic
from tests.helpers import OracleExtractor, text_layer

REF = date(2026, 6, 15)
CTX = RuleContext(today=REF)
HIDDEN_IBAN = "IBAN FR8909710020118316216477863"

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


def test_visible_synthetic_invoices_lose_no_word(tmp_path: Path) -> None:
    files = generate(9, tmp_path, seed=11, scan_ratio=0.0, anomaly_ratio=0.0, ref_date=REF)
    for file in files:
        document = load_document(file.document)
        assert document.hidden_text == (), file.document.name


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
