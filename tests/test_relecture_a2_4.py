"""Défauts trouvés par la relecture neuve n° 4 (lot A2), figés avant correction."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from invoice_ai.domain.decision import decide
from invoice_ai.domain.models import Invoice, LineItem, Party, RawInvoice, RawLineItem
from invoice_ai.domain.normalize import document_type, normalize, reverse_charge
from invoice_ai.domain.rules import validate
from invoice_ai.einvoice import read_einvoice
from invoice_ai.export import ExportError, ExportSettings, auxiliary_account, purchase_entries
from tests.einvoice_samples import Sample, cii_xml
from tests.test_modele_francais import CTX, codes, french

VALID = date(2026, 6, 15)


def booked(inv: Invoice) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for e in purchase_entries(1, inv, ExportSettings(), 1, VALID):
        out[e.account] = out.get(e.account, Decimal(0)) + e.debit - e.credit
    return out


def plain(**changes: object) -> Invoice:
    """Facture simple à un taux, sans lignes ni ventilation."""
    base: dict[str, object] = {
        "subtotal": Decimal(1000),
        "tax_rate": Decimal(20),
        "tax_amount": Decimal(200),
        "total": Decimal(1200),
        "vat_breakdown": [],
        "line_items": [],
        "discount": None,
    }
    return french(**(base | changes))


# 1. Pro forma, devis : pas des factures --------------------------------------------------------


@pytest.mark.parametrize(
    "title", ["FACTURE PRO FORMA", "Facture proforma n° 12", "Devis", "Bon de commande", "Quote"]
)
def test_proforma_and_quotes_are_not_invoices(title: str) -> None:
    assert document_type(title) == "other"
    inv = plain(document_type="other")
    issues = validate(inv, CTX)
    assert ("not_an_invoice", None) in codes(issues)
    assert decide(issues).status == "needs_review"
    with pytest.raises(ExportError, match="pas une facture"):
        purchase_entries(1, inv, ExportSettings(), 1, VALID)


def test_unknown_title_is_reported_by_normalize() -> None:
    issues = normalize(RawInvoice(document_type="Relevé de compte")).issues
    assert ("unknown_document_type", "document_type") in codes(issues)
    assert normalize(RawInvoice(document_type=None)).issues == []


# 2. Achat intracommunautaire par OCR -----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "VAT exempt intra-Community supply - Art. 138 Directive 2006/112/EC",
        "Exonération de TVA, article 262 ter I du CGI",
        "Livraison intracommunautaire exonérée",
    ],
)
def test_intra_community_mentions_are_reverse_charge(text: str) -> None:
    assert reverse_charge(text) is True


def test_eu_supplier_without_vat_is_reverse_charge_even_without_mention() -> None:
    vendor = Party(name="Acme GmbH", vat_id="DE136695976")
    inv = plain(vendor=vendor, tax_rate=Decimal(0), tax_amount=Decimal(0), total=Decimal(1000))
    issues = validate(inv, CTX)
    assert ("reverse_charge", None) in codes(issues)
    assert decide(issues).status == "needs_review"
    with pytest.raises(ExportError, match="autoliquidation"):
        purchase_entries(1, inv, ExportSettings(), 1, VALID)
    french_zero = plain(tax_rate=Decimal(0), tax_amount=Decimal(0), total=Decimal(1000))
    assert ("reverse_charge", None) not in codes(validate(french_zero, CTX))


# 3. Avoir d'acompte ----------------------------------------------------------------------------


def test_credit_note_on_a_deposit_reverses_the_advance_account() -> None:
    xml_type = read_einvoice(cii_xml(Sample(type_code="503"))).invoice.document_type
    assert xml_type == "prepayment_credit"
    assert document_type("Avoir d'acompte n° 4") == "prepayment_credit"
    deposit = booked(plain(document_type="prepayment"))
    credit = booked(plain(document_type="prepayment_credit", refers_to="AC-1"))
    total = {k: deposit.get(k, Decimal(0)) + credit.get(k, Decimal(0)) for k in deposit | credit}
    assert total == {"409100": Decimal(0), "401000": Decimal(0)}
    assert ("credit_note", None) in codes(validate(plain(document_type="prepayment_credit"), CTX))


# 4. Montants à trois décimales -----------------------------------------------------------------


def test_three_decimal_amounts_give_a_balanced_entry() -> None:
    inv = plain(subtotal=Decimal("33.335"), tax_amount=Decimal("6.667"), total=Decimal("40.002"))
    entries = purchase_entries(1, inv, ExportSettings(), 1, VALID)
    assert sum(e.debit for e in entries) == sum(e.credit for e in entries)


# 5. Remise par ligne ---------------------------------------------------------------------------


def test_line_discount_is_part_of_the_line_check() -> None:
    line = LineItem(
        description="x",
        quantity=Decimal(10),
        unit_price=Decimal(12),
        discount=Decimal(12),
        amount=Decimal(108),
    )
    inv = plain(subtotal=Decimal(108), tax_amount=Decimal("21.60"), total=Decimal("129.60"))
    assert ("line_amount_mismatch", "line_items.0.amount") not in codes(
        validate(inv.model_copy(update={"line_items": [line]}), CTX)
    )
    wrong = line.model_copy(update={"discount": None})
    assert ("line_amount_mismatch", "line_items.0.amount") in codes(
        validate(inv.model_copy(update={"line_items": [wrong]}), CTX)
    )


def test_line_discount_in_percent_is_read() -> None:
    raw = RawInvoice(
        line_items=[
            RawLineItem(quantity="10", unit_price="12,00", discount="10 %", amount="108,00")
        ]
    )
    (line,) = normalize(raw).invoice.line_items
    assert line.discount == Decimal("12.00")


def test_xml_line_allowance_is_read() -> None:
    xml = cii_xml(Sample()).replace(
        b"<ram:SpecifiedTradeSettlementLineMonetarySummation>",
        b"<ram:SpecifiedTradeAllowanceCharge><ram:ChargeIndicator><udt:Indicator>false"
        b"</udt:Indicator></ram:ChargeIndicator><ram:ActualAmount>100.00</ram:ActualAmount>"
        b"</ram:SpecifiedTradeAllowanceCharge>"
        b"<ram:SpecifiedTradeSettlementLineMonetarySummation>",
        1,
    )
    (line,) = read_einvoice(xml).invoice.line_items
    assert line.discount == Decimal("100.00")


# 6. Débours ------------------------------------------------------------------------------------


def test_disbursements_are_counted_and_booked() -> None:
    inv = plain(disbursements=Decimal(80), total=Decimal(1280))
    assert ("total_mismatch", "total") not in codes(validate(inv, CTX))
    entries = purchase_entries(1, inv, ExportSettings(), 1, VALID)
    assert sum(e.debit for e in entries) == sum(e.credit for e in entries) == Decimal(1280)
    assert any("Débours" in e.account_label for e in entries)


# 7. Compte auxiliaire stable -------------------------------------------------------------------


def test_auxiliary_account_does_not_depend_on_whether_siren_was_read() -> None:
    settings = ExportSettings()
    with_siren = Party(name="Durand SAS", siren="303265045")
    assert auxiliary_account(settings, with_siren) == auxiliary_account(
        settings, Party(name="Durand SAS")
    )
