"""Exemples officiels publics (GRILLE.md, A1) : lus avec les bonnes valeurs.

Valeurs attendues relevées dans le XML source à la main (voir `tests/fixtures/README.md`), pas
produites par le lecteur.
"""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.models import RawInvoice
from invoice_ai.domain.rules import RuleContext
from invoice_ai.einvoice import embedded_xml, read_einvoice
from invoice_ai.ocr import load_document
from invoice_ai.pipeline import process_document

FIXTURES = Path(__file__).parent / "fixtures"
OFFICIAL = FIXTURES / "officiels"


def fingerprints() -> dict[str, str]:
    text = (FIXTURES / "README.md").read_text(encoding="utf-8")
    pairs = (line.split() for line in text.splitlines() if line.count(" ") >= 2)
    return {p[1]: p[0] for p in pairs if len(p) == 2 and len(p[0]) == 64}


def test_official_files_are_the_published_ones() -> None:
    expected = fingerprints()
    assert len(expected) == 3
    for name, digest in expected.items():
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == digest, name
    assert "licence" in (FIXTURES / "README.md").read_text(encoding="utf-8").lower()


@pytest.mark.grille("A1", "exemples_officiels")
def test_official_en16931_cii_example_is_read_with_the_right_values() -> None:
    e = read_einvoice((OFFICIAL / "CII_example3.xml").read_bytes())
    inv = e.invoice
    assert (e.flavor, e.level, e.type_code) == ("factur-x", "en16931", "380")
    assert inv.invoice_number == "TOSL108"
    assert (inv.invoice_date, inv.due_date) == (date(2013, 4, 10), date(2013, 5, 10))
    assert inv.currency == "DKK"
    assert inv.vendor.name == "SubscriptionSeller"
    assert inv.vendor.vat_id == "DK16356706"
    assert inv.vendor.iban == "DK1212341234123412"
    assert inv.customer.name == "Buyercompany ltd"
    assert (inv.subtotal, inv.tax_amount, inv.total) == (Decimal(900), Decimal(225), Decimal(1125))
    assert inv.tax_rate == Decimal(25)


@pytest.mark.grille("A1", "exemples_officiels")
def test_official_en16931_ubl_example_is_read_with_the_right_values() -> None:
    e = read_einvoice((OFFICIAL / "ubl-tc434-example3.xml").read_bytes())
    inv = e.invoice
    assert (e.flavor, e.level) == ("ubl", "en16931")
    assert inv.invoice_number == "TOSL108"
    assert inv.currency == "DKK"
    assert inv.vendor.vat_id == "DK16356706"
    assert (inv.subtotal, inv.tax_amount, inv.total) == (
        Decimal("1700.00"),
        Decimal("305.00"),
        Decimal("2005.00"),
    )
    assert inv.tax_rate is None  # deux taux (25 % et 10 %) : pas de taux unique inventé
    assert len(inv.line_items) == 2


class NoLlm:
    def extract(self, document: OcrDocument) -> RawInvoice:
        raise AssertionError("le LLM ne doit pas être appelé")


@pytest.mark.grille("A1", "exemples_officiels")
def test_official_fnfe_facturx_pdf_is_read_and_matches_its_visible_text() -> None:
    path = OFFICIAL / "Facture_FR_BASICWL.pdf"
    xml = embedded_xml(path)
    assert xml is not None
    e = read_einvoice(xml)
    inv = e.invoice
    assert (e.flavor, e.level, e.type_code) == ("factur-x", "basicwl", "380")
    assert inv.invoice_number == "FA-2017-0010"
    assert (inv.invoice_date, inv.due_date) == (date(2017, 11, 13), date(2017, 12, 13))
    assert inv.vendor.name == "Au bon moulin"
    assert inv.vendor.vat_id == "FR11999999998"
    assert inv.vendor.iban == "FR2012421242124212421242124"
    assert inv.customer.name == "Ma jolie boutique"
    assert (inv.subtotal, inv.tax_amount, inv.total) == (
        Decimal("624.90"),
        Decimal("46.25"),
        Decimal("671.15"),
    )
    result = process_document(
        path, loader=load_document, extractor=NoLlm(), context=RuleContext(today=date(2017, 12, 1))
    )
    codes = {i.code for i in result.issues}
    assert "xml_visible_unreadable" not in codes, result.issues
    assert "xml_visible_mismatch" not in codes, result.issues
    assert result.structured == "xml:factur-x/basicwl"


def test_text_layer_of_a_real_facturx_pdf_is_readable() -> None:
    """Le PDF de la FNFE faisait planter la couche texte (texte plus court que ses boîtes)."""
    text = load_document(OFFICIAL / "Facture_FR_BASICWL.pdf").text
    assert "FA-2017-0010" in text
    assert "671,15" in text or "671.15" in text
