"""Défauts trouvés par la relecture neuve n° 6 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import nearest_label, title_issues
from invoice_ai.domain.models import Party, RawInvoice, RawLineItem
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import legal_mentions, reform_mentions, validate
from invoice_ai.einvoice import read_einvoice
from invoice_ai.export import ExportSettings, purchase_entries
from tests.einvoice_samples import DEFAULT, cii_xml
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import VALID, booked, plain


def page(text: str) -> OcrDocument:
    words = []
    for n, line in enumerate(text.strip().splitlines()):
        x = 10
        for w in line.split():
            words.append(OcrWord(w, 0.99, BBox(x, n * 20, len(w) * 8, 15), n))
            x += len(w) * 8 + 6
    return OcrDocument("x.png", "ocr", (OcrPage(1, 1000, 1000, tuple(words)),))


# 1. Libellés français courants -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "field"),
    [
        ("Total H.T.", "subtotal"),
        ("TOTAL H.T.", "subtotal"),
        ("Total hors taxes", "subtotal"),
        ("Total net HT", "subtotal"),
        ("Montant HT", "subtotal"),
        ("Total T.V.A.", "tax_amount"),
        ("T.V.A. 20 %", "tax_amount"),
        ("Total TVA", "tax_amount"),
        ("Total T.T.C.", "total"),
        ("Date limite de paiement :", "due_date"),
        ("Date de règlement :", "due_date"),
        ("Date de paiement :", "due_date"),
        ("Date :", "invoice_date"),
        ("Total TTC", "total"),
    ],
)
def test_common_french_labels(label: str, field: str) -> None:
    assert nearest_label(label) == field


# 2. Facture déjà payée -------------------------------------------------------------------------


def test_paid_invoice_stays_on_the_supplier_account() -> None:
    inv = plain(prepaid=Decimal(1200), amount_due=Decimal(0))
    entries = purchase_entries(1, inv, ExportSettings(), 1, VALID)
    assert not [e for e in entries if e.account.startswith("409")]
    assert all(e.debit or e.credit for e in entries)
    assert booked(inv)["401000"] == Decimal(-1200)


def test_final_invoice_still_settles_its_deposit() -> None:
    inv = plain(prepaid=Decimal(360), amount_due=Decimal(840))
    assert booked(inv)["409100"] == Decimal(-360)


# 3. TVA étrangère ------------------------------------------------------------------------------


def test_foreign_vat_is_not_deductible() -> None:
    hotel = Party(name="Hotel Adler GmbH", vat_id="DE136695976")
    inv = plain(
        vendor=hotel,
        subtotal=Decimal(400),
        tax_rate=Decimal(7),
        tax_amount=Decimal(28),
        total=Decimal(428),
    )
    issues = validate(inv, CTX)
    assert [i.severity for i in issues if i.code == "foreign_vat"] == ["info"]
    accounts = booked(inv)
    assert "445660" not in accounts
    assert accounts["607000"] == Decimal(428)
    assert ("foreign_vat", "tax_amount") not in codes(validate(plain(), CTX))


# 4. Type de document recoupé avec le texte -----------------------------------------------------


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("FACTURE D'ACOMPTE", "invoice"),
        ("FACTURE D'AVOIR", "invoice"),
        ("AVOIR", None),
        ("CREDIT NOTE", "invoice"),
    ],
)
def test_title_on_the_page_contradicting_the_type_is_flagged(title: str, kind: str | None) -> None:
    document = page(f"Dupont SARL\n{title}\nN° FA-1\nTotal TTC 1 200,00")
    issues = title_issues(kind, document)  # type: ignore[arg-type]
    assert [(i.code, i.field) for i in issues] == [("document_type_unconfirmed", "document_type")]


def test_matching_title_or_deposit_line_is_not_flagged() -> None:
    assert title_issues("credit_note", page("AVOIR\nN° AV-1")) == []
    assert title_issues("invoice", page("FACTURE\nN° FA-1")) == []
    bottom = "FACTURE\nN° FA-1\nl1\nl2\nl3\nl4\nl5\nl6\nl7\nAcompte versé 300,00\nNet à payer 900"
    assert title_issues("invoice", page(bottom)) == []


# 5. Unité écrite avec la quantité ou le prix ---------------------------------------------------


@pytest.mark.parametrize(
    ("quantity", "unit_price", "q", "p"),
    [
        ("3 h", "150,00", "3", "150.00"),
        ("2 jours", "450,00 €/jour", "2", "450.00"),
        ("1 forfait", "900,00 € HT", "1", "900.00"),
        ("10 pcs", "12,50", "10", "12.50"),
    ],
)
def test_units_after_quantity_and_price_are_ignored(
    quantity: str, unit_price: str, q: str, p: str
) -> None:
    raw = RawInvoice(line_items=[RawLineItem(quantity=quantity, unit_price=unit_price)])
    result = normalize(raw)
    (line,) = result.invoice.line_items
    assert (line.quantity, line.unit_price) == (Decimal(q), Decimal(p))
    assert not [i for i in result.issues if i.field and i.field.startswith("line_items")]


# 6. SIREN du client sans n° de TVA -------------------------------------------------------------


def test_customer_siren_is_asked_without_vat_number() -> None:
    inv = plain(customer=Party(name="Client SA"))
    issues = reform_mentions(inv, CTX)
    assert any("SIREN du client" in i.message for i in issues)
    foreign = plain(customer=Party(name="Kunde GmbH", vat_id="DE136695976"))
    assert not any("SIREN du client" in i.message for i in reform_mentions(foreign, CTX))


# 7. Mentions légales des notes Factur-X --------------------------------------------------------


def test_legal_mentions_are_read_from_xml_notes() -> None:
    notes = "".join(
        f"<ram:IncludedNote><ram:Content>{text}</ram:Content>"
        f"<ram:SubjectCode>{code}</ram:SubjectCode></ram:IncludedNote>"
        for code, text in (
            ("PMD", "Pénalités de retard : 3 fois le taux d'intérêt légal"),
            ("PMT", "Indemnité forfaitaire pour frais de recouvrement : 40 EUR"),
            ("AAB", "Pas d'escompte pour paiement anticipé"),
            ("ABL", "RCS Paris 303 265 045"),
        )
    )
    xml = cii_xml(DEFAULT).replace(
        b"</ram:IssueDateTime>", b"</ram:IssueDateTime>" + notes.encode(), 1
    )
    inv = read_einvoice(xml).invoice
    assert inv.recovery_fee == Decimal(40)
    assert inv.vendor.rcs == "RCS Paris 303 265 045"
    assert legal_mentions(inv, CTX) == []
