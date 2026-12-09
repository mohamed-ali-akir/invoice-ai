import json
import random
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
import pytest
from stdnum import iban
from stdnum.eu import vat as eu_vat
from stdnum.gb import vat as gb_vat

from invoice_ai.synth import generate
from invoice_ai.synth.model import ANOMALIES, build_invoice, is_valid_vat, make_vendor_pool
from invoice_ai.synth.render import plain

REF = date(2026, 6, 15)
Truth = dict[str, Any]


@pytest.fixture(scope="module")
def batch(tmp_path_factory: pytest.TempPathFactory) -> list[Truth]:
    out = tmp_path_factory.mktemp("synth")
    files = generate(24, out, seed=11, scan_ratio=0.5, anomaly_ratio=0.5, ref_date=REF)
    return [json.loads(f.truth.read_text(encoding="utf-8")) | {"_dir": str(out)} for f in files]


def test_each_invoice_has_document_and_truth(batch: list[Truth]) -> None:
    for truth in batch:
        assert (Path(truth["_dir"]) / truth["file"]).exists()
    assert {Path(t["file"]).suffix for t in batch} == {".pdf", ".png"}


def test_clean_invoices_are_arithmetically_consistent(batch: list[Truth]) -> None:
    for truth in batch:
        if truth["anomalies"]:
            continue
        lines = sum(Decimal(line["amount"]) for line in truth["lines"])
        assert lines == Decimal(truth["subtotal"])
        assert Decimal(truth["subtotal"]) + Decimal(truth["tax_amount"]) == Decimal(truth["total"])


def test_clean_identifiers_have_valid_checksums(batch: list[Truth]) -> None:
    for truth in batch:
        if "invalid_vat" in truth["anomalies"] or "invalid_iban" in truth["anomalies"]:
            continue
        vat = truth["vendor"]["vat_id"]
        if vat and vat.startswith("FR"):
            assert eu_vat.is_valid(vat), vat
        if vat and vat.startswith("GB"):
            assert gb_vat.is_valid(vat), vat
        if truth["vendor"]["iban"]:
            assert iban.is_valid(truth["vendor"]["iban"])


def test_planted_anomalies_are_real(batch: list[Truth]) -> None:
    planted = [t for t in batch if t["anomalies"]]
    assert len(planted) == 12
    for truth in planted:
        (kind,) = truth["anomalies"]
        assert kind in ANOMALIES
        if kind == "total_mismatch":
            assert Decimal(truth["subtotal"]) + Decimal(truth["tax_amount"]) != Decimal(
                truth["total"]
            )
        if kind == "missing_invoice_number":
            assert truth["invoice_number"] is None
        if kind == "invalid_vat":
            assert not eu_vat.is_valid(truth["vendor"]["vat_id"]) and not gb_vat.is_valid(
                truth["vendor"]["vat_id"]
            )
        if kind == "due_before_issue":
            assert truth["due_date"] < truth["invoice_date"]
        if kind == "line_sum_mismatch":
            lines = sum(Decimal(line["amount"]) for line in truth["lines"])
            assert lines != Decimal(truth["subtotal"])
        if kind == "invalid_iban":
            assert not iban.is_valid(truth["vendor"]["iban"])
        if kind == "duplicate":
            earlier = [
                t
                for t in batch
                if t["id"] < truth["id"]
                and t["vendor"]["vat_id"] == truth["vendor"]["vat_id"]
                and t["vendor"]["name"] == truth["vendor"]["name"]
            ]
            assert truth["invoice_number"] in {t["invoice_number"] for t in earlier}
        if kind == "ambiguous_date":
            assert truth["date_style"] in {"us_numeric", "gb_numeric"}
            assert truth["invoice_date"] <= truth["ref_date"]
            day = date.fromisoformat(truth["invoice_date"])
            assert day.day <= 12 and day.day != day.month


def test_generation_is_deterministic(tmp_path: Path) -> None:
    first = generate(3, tmp_path / "a", seed=5, ref_date=REF)
    second = generate(3, tmp_path / "b", seed=5, ref_date=REF)
    assert [f.invoice.truth() for f in first] == [f.invoice.truth() for f in second]


def test_decimal_formatting_never_uses_exponent() -> None:
    assert plain(Decimal("20")) == "20"
    assert plain(Decimal("5.50")) == "5.5"


@pytest.mark.parametrize("anomaly", ["invalid_vat", "invalid_iban"])
def test_checksum_corruption_always_breaks_the_checksum(anomaly: str) -> None:
    for seed in range(300):
        rng = random.Random(seed)
        inv = build_invoice(1, rng, make_vendor_pool(rng), [], REF, [anomaly])
        if not inv.anomalies:
            continue  # fournisseur américain sans TVA : anomalie inapplicable
        if anomaly == "invalid_vat":
            assert inv.vendor.vat_id and not is_valid_vat(inv.vendor.vat_id), seed
        else:
            assert inv.vendor.iban and not iban.is_valid(inv.vendor.iban), seed


def test_ambiguous_date_never_lands_in_the_future() -> None:
    for seed in range(300):
        rng = random.Random(seed)
        inv = build_invoice(1, rng, make_vendor_pool(rng), [], REF, ["ambiguous_date"])
        assert inv.invoice_date <= REF, seed


def test_printed_values_are_visible_in_the_pdf_text(batch: list[Truth]) -> None:
    """La vérité décrit ce qui est imprimé : le numéro, la TVA, l'IBAN et le total sont lisibles."""
    pdfs = [t for t in batch if t["file"].endswith(".pdf")]
    assert pdfs
    for truth in pdfs:
        document = pdfium.PdfDocument(Path(truth["_dir"]) / truth["file"])
        text = document[0].get_textpage().get_text_range()
        document.close()
        expected = [truth["invoice_number"], truth["vendor"]["vat_id"], truth["vendor"]["iban"]]
        for value in filter(None, expected):
            assert value in text, (truth["id"], value)
        total_digits = truth["total"].replace(".", "")
        assert total_digits in re.sub(r"[^0-9]", "", text), (truth["id"], truth["total"])
