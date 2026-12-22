import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from invoice_ai.domain.document import BBox
from invoice_ai.ocr import load_document, load_document_with_images
from invoice_ai.ocr import loader as ocr_loader
from invoice_ai.ocr import tesseract as ocr_tesseract
from invoice_ai.ocr.layout import assign_lines
from invoice_ai.ocr.preprocess import estimate_skew, to_gray
from invoice_ai.ocr.settings import tesseract_available
from invoice_ai.ocr.tesseract import fix_o_zero, words_from_data
from invoice_ai.synth import generate

REF = date(2026, 6, 15)
needs_tesseract = pytest.mark.skipif(not tesseract_available(), reason="Tesseract absent")


def compact(text: str) -> str:
    return "".join(text.split()).upper()


@pytest.fixture(scope="module")
def digital(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    out = tmp_path_factory.mktemp("pdf")
    [file] = generate(1, out, seed=3, scan_ratio=0.0, anomaly_ratio=0.0, ref_date=REF)
    return file.document, json.loads(file.truth.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def scan(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    out = tmp_path_factory.mktemp("scan")
    [file] = generate(1, out, seed=5, scan_ratio=1.0, anomaly_ratio=0.0, ref_date=REF)
    return file.document, json.loads(file.truth.read_text(encoding="utf-8"))


@needs_tesseract
def test_text_layer_is_read_from_the_pdf(
    digital: tuple[Path, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = count_tesseract_calls(monkeypatch)
    path, truth = digital
    loaded = load_document_with_images(path)
    doc = loaded.document

    assert len(calls) == 1, "une seule relecture : la page qui porte l'IBAN"
    assert doc.kind == "text_layer"
    assert doc.mean_confidence == 1.0
    assert truth["invoice_number"] in doc.text
    assert compact(truth["vendor"]["iban"]) in compact(doc.text)

    page = doc.pages[0]
    image = loaded.images[0]
    assert (page.width, page.height) == image.size
    for word in page.words:
        box = word.bbox
        assert box.left >= 0 and box.left + box.width <= page.width
        assert box.top >= 0 and box.top + box.height <= page.height


def count_tesseract_calls(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    real = ocr_tesseract.run_tesseract

    def counted(*args: Any, **kwargs: Any) -> dict[str, list[Any]]:
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(ocr_tesseract, "run_tesseract", counted)
    monkeypatch.setattr(ocr_loader, "run_tesseract", counted)
    return calls


def text_page(canvas: Canvas, lines: list[str]) -> None:
    canvas.setFont("Helvetica", 11)
    for index, line in enumerate(lines):
        canvas.drawString(60, 780 - 18 * index, line)
    canvas.showPage()


def test_text_layer_without_identifier_is_not_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = count_tesseract_calls(monkeypatch)
    path = tmp_path / "plain.pdf"
    canvas = Canvas(str(path), pagesize=A4)
    text_page(canvas, ["Conditions générales de vente", "Paiement à trente jours fin de mois"])
    canvas.save()
    doc = load_document(path)
    assert doc.kind == "text_layer" and "trente jours" in doc.text
    assert calls == []


def scanned_note() -> Image.Image:
    image = Image.new("RGB", (2480, 3508), "white")
    font = ImageFont.load_default(size=60)
    ImageDraw.Draw(image).text((200, 300), "BON DE LIVRAISON BL-48213", fill="black", font=font)
    return image


@needs_tesseract
def test_mixed_pdf_reads_each_page_its_own_way(tmp_path: Path) -> None:
    path = tmp_path / "mixed.pdf"
    canvas = Canvas(str(path), pagesize=A4)
    text_page(canvas, ["Facture FAC-2026-0042", "Total TTC 1 200,00 EUR"])
    canvas.drawImage(ImageReader(scanned_note()), 0, 0, width=A4[0], height=A4[1])
    canvas.showPage()
    canvas.save()

    loaded = load_document_with_images(path)
    doc = loaded.document
    first, second = doc.pages
    assert "FAC-2026-0042" in first.text
    assert all(word.confidence == 1.0 for word in first.words)
    assert "BL-48213" in second.text
    assert all(word.confidence < 1.0 for word in second.words)
    assert doc.kind == "ocr"
    assert [image.size for image in loaded.images] == [(p.width, p.height) for p in doc.pages]


def test_text_layer_boxes_cover_ink(digital: tuple[Path, dict[str, Any]]) -> None:
    path, truth = digital
    loaded = load_document_with_images(path)
    gray = to_gray(loaded.images[0])
    [word] = [w for w in loaded.document.words if w.text == truth["invoice_number"]]
    box = word.bbox
    crop = gray[box.top : box.top + box.height, box.left : box.left + box.width]
    assert crop.min() < 100


@needs_tesseract
def test_scan_is_read_by_ocr(scan: tuple[Path, dict[str, Any]]) -> None:
    path, truth = scan
    doc = load_document(path)
    assert doc.kind == "ocr"
    assert compact(truth["invoice_number"]) in compact(doc.text)
    assert 0.5 < doc.mean_confidence <= 1.0
    assert all(0.0 <= w.confidence <= 1.0 and w.text.strip() for w in doc.words)


@pytest.mark.parametrize("angle", [3.0, -3.0, 1.5])
def test_skew_is_estimated(digital: tuple[Path, dict[str, Any]], angle: float) -> None:
    image = load_document_with_images(digital[0]).images[0].convert("L")
    rotated = image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)
    assert estimate_skew(to_gray(rotated)) == pytest.approx(angle, abs=0.5)


def test_straight_page_has_no_skew(digital: tuple[Path, dict[str, Any]]) -> None:
    image = load_document_with_images(digital[0]).images[0]
    assert abs(estimate_skew(to_gray(image))) < 0.2


def test_lines_are_rebuilt_from_positions() -> None:
    boxes = [
        BBox(300, 102, 80, 20),
        BBox(10, 40, 60, 20),
        BBox(10, 100, 60, 24),
        BBox(90, 44, 40, 14),
    ]
    assert assign_lines(boxes) == [1, 0, 1, 0]


def test_tesseract_rows_become_words_and_lines() -> None:
    data: dict[str, list[Any]] = {
        "text": ["", "Total", "TTC", "  ", "1 234,56", "FACTURE"],
        "conf": [-1, 96, 91, 95, 88.5, -1],
        "block_num": [1, 2, 2, 2, 3, 1],
        "par_num": [1, 1, 1, 1, 1, 1],
        "line_num": [1, 1, 1, 1, 1, 1],
        "left": [0, 10, 70, 100, 400, 10],
        "top": [0, 200, 200, 200, 201, 20],
        "width": [0, 50, 30, 5, 80, 90],
        "height": [0, 12, 12, 12, 12, 14],
    }
    words = words_from_data(data)
    assert [w.text for w in words] == ["Total", "TTC", "1 234,56"]
    assert [w.line for w in words] == [0, 0, 1]
    assert words[0].confidence == pytest.approx(0.96)
    assert words[2].bbox == BBox(400, 201, 80, 12)


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        ("FACO3475", "FAC03475"),
        ("INV0O0806", "INV000806"),
        ("FRO6005961230", "FR06005961230"),
        ("GBO7VTEQ89566", "GB07VTEQ89566"),
        ("FACOO865", "FAC00865"),
        ("FACQ0277", "FAC00277"),
        ("FACQO714", "FAC00714"),
        ("REQ0001931", "REQ0001931"),
        ("SQ03548", "SQ03548"),
        ("2026Q1", "2026Q1"),
        ("2026Q04", "2026Q04"),
        ("PO-60566", "PO-60566"),
        ("BONJOUR", "BONJOUR"),
        ("Total", "Total"),
    ],
)
def test_o_read_before_digit_becomes_zero(read: str, expected: str) -> None:
    assert fix_o_zero(read) == expected


def test_unsupported_format_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "note.txt"
    path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="format"):
        load_document(path)


@needs_tesseract
def test_multipage_tiff(tmp_path: Path, scan: tuple[Path, dict[str, Any]]) -> None:
    page = Image.open(scan[0]).convert("L")
    blank = Image.fromarray(np.full((200, 300), 255, dtype=np.uint8))
    path = tmp_path / "two.tiff"
    page.save(path, save_all=True, append_images=[blank])
    doc = load_document(path)
    assert [p.number for p in doc.pages] == [1, 2]
    assert doc.pages[1].words == ()
