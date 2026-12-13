"""Défauts trouvés par la relecture neuve n° 11 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.decision import decide
from invoice_ai.domain.grounding import title_issues, unread_mentions
from invoice_ai.domain.rules import validate
from invoice_ai.einvoice import read_einvoice
from invoice_ai.export import ExportSettings, purchase_entries
from tests.einvoice_samples import DEFAULT, cii_xml
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import VALID, booked, plain
from tests.test_relecture_a2_6 import page

HEADER = "Dupont SARL\n12 rue des Lilas\nBâtiment B\n75011 Paris\nTél. 01 23 45 67 89\nSIRET 30326504500011\nRCS Paris"

# 1. Titre pro forma ou devis, titre sous l'en-tête ---------------------------------------------


@pytest.mark.parametrize(
    "title", ["FACTURE PRO FORMA N° FA-2026-118", "DEVIS N° D-2026-118", "Bon de commande n° 4"]
)
def test_quote_or_pro_forma_title_contradicting_the_type_is_flagged(title: str) -> None:
    for kind in ("invoice", None):
        issues = title_issues(kind, page(f"Dupont SARL\n{title}\nTotal TTC 1 440,00"))  # type: ignore[arg-type]
        assert [(i.code, i.field) for i in issues] == [
            ("document_type_unconfirmed", "document_type")
        ]


def test_quote_reference_inside_an_invoice_header_is_not_flagged() -> None:
    document = page("FACTURE N° FA-1\nRéf. devis : D-12\nBon de commande : PO-77")
    assert title_issues("invoice", document) == []


def test_title_below_a_long_supplier_header_is_checked() -> None:
    document = page(f"{HEADER}\nFACTURE D'ACOMPTE N° AC-1\nTotal TTC 1 440,00")
    issues = title_issues("invoice", document)
    assert [(i.code, i.field) for i in issues] == [("document_type_unconfirmed", "document_type")]


# 2. Acompte déduit comme remise de pied en Factur-X --------------------------------------------


def deposit_as_allowance_xml() -> bytes:
    xml = cii_xml(DEFAULT).decode()
    allowance = (
        "<ram:SpecifiedTradeAllowanceCharge><ram:ChargeIndicator><udt:Indicator>false"
        "</udt:Indicator></ram:ChargeIndicator><ram:ActualAmount>300.00</ram:ActualAmount>"
        "<ram:Reason>Acompte versé - facture AC-1</ram:Reason>"
        "<ram:CategoryTradeTax><ram:TypeCode>VAT</ram:TypeCode>"
        "<ram:CategoryCode>S</ram:CategoryCode>"
        "<ram:RateApplicablePercent>20.00</ram:RateApplicablePercent></ram:CategoryTradeTax>"
        "</ram:SpecifiedTradeAllowanceCharge>"
    )
    for old, new in (
        ("<ram:SpecifiedTradePaymentTerms>", allowance + "<ram:SpecifiedTradePaymentTerms>"),
        ("<ram:CalculatedAmount>200.00", "<ram:CalculatedAmount>140.00"),
        ("<ram:BasisAmount>1000.00", "<ram:BasisAmount>700.00"),
        (
            "<ram:TaxBasisTotalAmount>1000.00",
            "<ram:AllowanceTotalAmount>300.00</ram:AllowanceTotalAmount>"
            "<ram:TaxBasisTotalAmount>700.00",
        ),
        (
            '<ram:TaxTotalAmount currencyID="EUR">200.00',
            '<ram:TaxTotalAmount currencyID="EUR">140.00',
        ),
        ("<ram:GrandTotalAmount>1200.00", "<ram:GrandTotalAmount>840.00"),
        ("<ram:DuePayableAmount>1200.00", "<ram:DuePayableAmount>840.00"),
    ):
        assert old in xml, old
        xml = xml.replace(old, new, 1)
    return xml.encode()


def test_deposit_deducted_as_a_document_allowance_goes_to_review() -> None:
    inv = read_einvoice(deposit_as_allowance_xml()).invoice
    assert inv.discount == Decimal("300.00")
    issues = validate(inv, CTX)
    assert ("deposit_deducted_in_lines", "discount") in codes(issues)
    assert decide(issues).status == "needs_review"


# 3. Acompte non lu, autres libellés ------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Acompte reçu le 01/10/2026 - 3 600,00 €",
        "Acompte payé (facture AC-12) - 3 600,00 €",
        "Déjà réglé 3 600,00 €",
        "Acompte n° AC-12 du 01/10/2026 - 3 600,00 €",
    ],
)
def test_deposit_wordings_or_a_different_amount_due_are_flagged(line: str) -> None:
    inv = plain(subtotal=Decimal(10000), tax_amount=Decimal(2000), total=Decimal(12000))
    text = f"Total TTC 12 000,00 €\n{line}\nNet à payer 8 400,00 €"
    assert ("deposit_unread", "prepaid") in [
        (i.code, i.field) for i in unread_mentions(inv, page(text))
    ]


def test_amount_due_alone_different_from_the_total_is_flagged() -> None:
    inv = plain(subtotal=Decimal(10000), tax_amount=Decimal(2000), total=Decimal(12000))
    text = "Total TTC 12 000,00 €\nNet à payer 8 400,00 €"
    assert ("deposit_unread", "prepaid") in [
        (i.code, i.field) for i in unread_mentions(inv, page(text))
    ]
    same = "Total TTC 12 000,00 €\nNet à payer 12 000,00 €"
    assert unread_mentions(inv, page(same)) == []


# 4. Débours compris dans le Total HT -----------------------------------------------------------


def test_disbursements_included_in_the_subtotal() -> None:
    inv = plain(
        subtotal=Decimal(1050),
        disbursements=Decimal(50),
        tax_amount=Decimal(200),
        total=Decimal(1250),
    )
    assert ("total_mismatch", "total") not in codes(validate(inv, CTX))
    accounts = booked(inv)
    assert sum(accounts.values()) == 0
    assert accounts["401000"] == Decimal(-1250)
    assert accounts["445660"] == Decimal(200)


# 5. Avoir imprimé en négatif avec des débours --------------------------------------------------


def test_negative_credit_note_with_disbursements() -> None:
    inv = plain(
        document_type="credit_note",
        refers_to="FA-1",
        subtotal=Decimal(-1000),
        tax_amount=Decimal(-200),
        disbursements=Decimal(50),
        total=Decimal(-1250),
    )
    assert ("total_mismatch", "total") not in codes(validate(inv, CTX))
    entries = purchase_entries(1, inv, ExportSettings(), 1, VALID)
    assert sum(e.debit for e in entries) == sum(e.credit for e in entries) == Decimal(1250)
