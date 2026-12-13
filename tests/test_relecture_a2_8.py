"""Défauts trouvés par la relecture neuve n° 8 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.decision import decide
from invoice_ai.domain.models import LineItem
from invoice_ai.domain.normalize import document_type
from invoice_ai.domain.rules import validate
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import booked, plain

# 1. « FACTURE AVOIR », « Facture - Acompte » ---------------------------------------------------


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("FACTURE AVOIR", "credit_note"),
        ("Facture - Avoir", "credit_note"),
        ("Facture / Avoir n° 7", "credit_note"),
        ("FACTURE ACOMPTE", "prepayment"),
        ("Facture n° 12 - Acompte 30 %", "prepayment"),
        ("FACTURE\nAcompte n°1 sur devis", "prepayment"),
        # Inchangés : l'avoir ou l'acompte cité plus loin ne fait pas le type.
        ("Facture rectificative annulant l'avoir AV-12", "invoice"),
        ("Facture (remplace l'avoir n° AV-3)", "invoice"),
        ("Facture de solde (acompte déduit)", "invoice"),
    ],
)
def test_avoir_or_acompte_right_after_facture(title: str, kind: str) -> None:
    assert document_type(title) == kind


# 2. Relevé, récapitulatif, relance -------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "RELEVÉ DE FACTURES",
        "Relevé mensuel de factures",
        "Récapitulatif de facturation",
        "Relance : facture impayée",
    ],
)
def test_statements_and_reminders_are_not_invoices(title: str) -> None:
    assert document_type(title) == "other"


# 3 et 5. Facture qui renvoie à une autre sans acompte lu ---------------------------------------


def test_deposit_deducted_as_a_negative_line_goes_to_review() -> None:
    lines = [
        LineItem(description="Travaux", amount=Decimal(10000)),
        LineItem(description="Acompte versé (facture AC-1)", amount=Decimal(-3000)),
    ]
    inv = plain(
        line_items=lines, subtotal=Decimal(7000), tax_amount=Decimal(1400), total=Decimal(8400)
    )
    issues = validate(inv, CTX)
    assert ("deposit_deducted_in_lines", "line_items.1.amount") in codes(issues)
    assert decide(issues).status == "needs_review"


def test_invoice_referring_to_another_without_deposit_goes_to_review() -> None:
    issues = validate(plain(refers_to="FA-2026-001"), CTX)
    assert ("invoice_with_reference", "refers_to") in codes(issues)
    assert decide(issues).status == "needs_review"
    final = plain(refers_to="AC-1", prepaid=Decimal(360), amount_due=Decimal(840))
    assert ("invoice_with_reference", "refers_to") not in codes(validate(final, CTX))


# 4. Lignes en TTC ------------------------------------------------------------------------------


def test_lines_written_with_tax_included_are_accepted() -> None:
    lines = [LineItem(description="Menu", amount=Decimal(700)), LineItem(amount=Decimal(500))]
    inv = plain(line_items=lines)
    assert ("line_sum_mismatch", "subtotal") not in codes(validate(inv, CTX))


# 7. Frais de port après le sous-total HT -------------------------------------------------------


def test_shipping_added_after_the_subtotal() -> None:
    inv = plain(
        line_items=[LineItem(description="Article", amount=Decimal(100))],
        subtotal=Decimal(100),
        charges=Decimal(10),
        tax_amount=Decimal(22),
        total=Decimal(132),
    )
    found = codes(validate(inv, CTX))
    for code, field in (
        ("total_mismatch", "total"),
        ("line_sum_mismatch", "subtotal"),
        ("tax_rate_mismatch", "tax_amount"),
    ):
        assert (code, field) not in found
    accounts = booked(inv)
    assert accounts["607000"] == Decimal(110)
    assert accounts["445660"] == Decimal(22)
