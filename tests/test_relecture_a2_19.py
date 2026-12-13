"""Défauts trouvés par la relecture neuve n° 19 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import ground, label_issues, unread_mentions
from invoice_ai.domain.models import LineItem, RawInvoice, RawLineItem
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import validate
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page

# 1. Facture d'acompte titrée « FACTURE » -------------------------------------------------------


def test_invoice_whose_only_line_is_a_deposit_goes_to_review() -> None:
    inv = plain(
        subtotal=Decimal(300),
        tax_amount=Decimal(60),
        total=Decimal(360),
        line_items=[
            LineItem(description="Acompte de 30 % sur devis n° D-2026-088", amount=Decimal(300))
        ],
    )
    assert ("deposit_invoice_probable", "document_type") in codes(validate(inv, CTX))


def test_invoice_with_ordinary_lines_is_not_a_deposit() -> None:
    inv = plain(
        line_items=[
            LineItem(description="Pose de carrelage", amount=Decimal(800)),
            LineItem(description="Fournitures", amount=Decimal(200)),
        ]
    )
    assert ("deposit_invoice_probable", "document_type") not in codes(validate(inv, CTX))


# 2. TVA : taux lu, montant non lu --------------------------------------------------------------


def test_rate_read_without_vat_amount_is_flagged() -> None:
    inv = plain(subtotal=None, tax_amount=None, tax_rate=Decimal(10), total=Decimal(44))
    text = "TICKET N° 4521\nTotal TTC 44,00 €\ndont TVA 10 % 4,00 €"
    assert "tax_unread" in [i.code for i in unread_mentions(inv, page(text))]


def test_zero_rate_counts_as_read() -> None:
    inv = plain(tax_amount=None, tax_rate=Decimal(0), total=Decimal(1000))
    text = "FACTURE N° 1\nTotal 1 000,00 €\nTVA 0 % - exonération"
    assert unread_mentions(inv, page(text)) == []


# 3. Échéance « À payer avant le … » ------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "A payer avant le 04/01/2027",
        "À payer le 04/01/2027",
        "Montant à régler avant le 04/01/2027",
        "Date limite : 04/01/2027",
        "Date d'exigibilité : 04/01/2027",
    ],
)
def test_due_date_labels(line: str) -> None:
    raw = RawInvoice(due_date="04/01/2027")
    document = page(f"FACTURE N° FA-1\n{line}")
    assert [(i.code, i.field) for i in label_issues(ground(raw, document), document)] == []


# 4. Quantité « Forfait » -----------------------------------------------------------------------


@pytest.mark.parametrize("quantity", ["Forfait", "Ft", "Ens.", "-", "Lot"])
def test_quantity_written_as_a_word(quantity: str) -> None:
    raw = RawInvoice(
        language="fr",
        line_items=[RawLineItem(description="Main d'œuvre", quantity=quantity, amount="350,00")],
    )
    result = normalize(raw)
    assert [i.code for i in result.issues] == []
    assert result.invoice.line_items[0].quantity is None


# 5. Avoir « 2 × 85,00 = -170,00 » --------------------------------------------------------------


def test_credit_note_line_with_positive_quantity_and_negative_amount() -> None:
    inv = plain(
        document_type="credit_note",
        refers_to="FA-1",
        subtotal=Decimal(-170),
        tax_amount=Decimal(-34),
        total=Decimal(-204),
        line_items=[
            LineItem(
                description="Retour",
                quantity=Decimal(2),
                unit_price=Decimal(85),
                amount=Decimal(-170),
            )
        ],
    )
    assert ("line_amount_mismatch", "line_items.0.amount") not in codes(validate(inv, CTX))


# 6. Signe ou symbole perdu par le modèle -------------------------------------------------------


@pytest.mark.parametrize(
    ("printed", "read", "path"),
    [
        ("Remise -100,00 €", "100,00", "discount"),
        ("Total TTC 1 200,00€", "1 200,00", "total"),
    ],
)
def test_sign_or_glued_symbol_lost_by_the_model(printed: str, read: str, path: str) -> None:
    raw = RawInvoice(**{path: read})
    evidence = ground(raw, page(f"FACTURE N° FA-1\n{printed}"))[path]
    assert evidence.match >= 0.99
