"""Défauts trouvés par la relecture neuve n° 21 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import correction_mentions, ground, label_issues, unread_mentions
from invoice_ai.domain.models import Invoice, RawInvoice, RawLineItem
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.structured import DOCUMENT_TYPES, document_type_issues
from invoice_ai.export import ExportSettings, exportable
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page

# 1. Facture rectificative en XML ---------------------------------------------------------------


@pytest.mark.parametrize("code", ["384", "471", "472", "473"])
def test_corrective_type_code_without_reference_goes_to_review(code: str) -> None:
    assert [i.code for i in document_type_issues(code, Invoice())] == ["correction_unread"]


def test_corrective_type_code_with_its_reference_is_left_to_the_rules() -> None:
    assert document_type_issues("384", Invoice(refers_to="FA-2026-0007")) == []


def test_corrective_title_on_the_visible_page_of_a_factur_x() -> None:
    document = page("FACTURE RECTIFICATIVE\nAnnule et remplace FA-2026-0007\nTotal TTC 1 200,00")
    assert [i.code for i in correction_mentions(Invoice(), document)] == ["correction_unread"]


# 2. Acompte déduit, ni acompte ni net lus ------------------------------------------------------


@pytest.mark.parametrize(
    ("deposit", "due"),
    [
        ("Acompte de 30 %", "Total à payer"),
        ("Acompte", "Solde à régler"),
        ("Acompte", "Reste à régler"),
        ("Acompte", "Net à régler"),
        ("Acompte du 12/05/2026", "Reste dû"),
        ("Déjà réglé", "Reste dû"),
        ("Acompte encaissé", "Montant dû"),
    ],
)
def test_deposit_deducted_with_common_labels(deposit: str, due: str) -> None:
    inv = plain(subtotal=Decimal(10000), tax_amount=Decimal(2000), total=Decimal(12000))
    text = f"FACTURE N° 1\nTotal TTC 12 000,00\n{deposit} -3 600,00\n{due} 8 400,00"
    assert "deposit_unread" in [i.code for i in unread_mentions(inv, page(text))]


def test_total_copied_as_amount_due_is_caught() -> None:
    inv = plain(
        subtotal=Decimal(10000),
        tax_amount=Decimal(2000),
        total=Decimal(12000),
        amount_due=Decimal(12000),
    )
    text = "FACTURE N° 1\nTotal TTC 12 000,00\nAcompte versé -3 600,00\nNet à payer 8 400,00"
    assert "deposit_unread" in [i.code for i in unread_mentions(inv, page(text))]


def test_total_to_pay_equal_to_the_total_stays_quiet() -> None:
    text = "FACTURE N° 1\nTotal TTC 1 200,00\nTotal à payer 1 200,00"
    assert unread_mentions(plain(), page(text)) == []


# 3. Écriture « à faire à la main » refusée à l'export ------------------------------------------


@pytest.mark.parametrize(
    "code", ["deposit_deducted_in_lines", "document_type_unconfirmed", "deposit_unread"]
)
def test_export_holds_invoices_flagged_for_a_manual_entry(code: str) -> None:
    kept, rejected = exportable(
        [(1, plain())], ExportSettings(), plain().invoice_date, issue_codes={1: {code}}
    )
    assert kept == []
    assert len(rejected) == 1 and "à la main" in rejected[0]


def test_export_keeps_invoices_without_such_flags() -> None:
    kept, _ = exportable(
        [(1, plain())], ExportSettings(), plain().invoice_date, issue_codes={1: {"not_grounded"}}
    )
    assert [doc for doc, _ in kept] == [1]


# 4. Codes d'affacturage ------------------------------------------------------------------------


def test_factoring_codes_are_known() -> None:
    assert DOCUMENT_TYPES["393"] == "invoice"
    assert DOCUMENT_TYPES["501"] == "invoice"
    assert document_type_issues("393", Invoice()) == []


# 5. « Votre référence » ------------------------------------------------------------------------


def test_your_reference_is_a_purchase_order_label() -> None:
    raw = RawInvoice(purchase_order="4500012345")
    document = page("FACTURE N° FA-1\nVotre référence : 4500012345")
    assert label_issues(ground(raw, document), document) == []


# 6. Quantité à trois décimales avec remise -----------------------------------------------------


def test_three_decimal_quantity_with_a_line_discount() -> None:
    raw = RawInvoice(
        language="fr",
        line_items=[
            RawLineItem(
                description="Câble",
                quantity="3,000",
                unit_price="100,00",
                discount="30,00",
                amount="270,00",
            )
        ],
    )
    result = normalize(raw)
    assert "ambiguous_amount" not in [i.code for i in result.issues]
    assert result.invoice.line_items[0].quantity == Decimal(3)
