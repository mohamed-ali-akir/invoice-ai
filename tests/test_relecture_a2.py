"""Défauts trouvés par la relecture neuve n° 2 (lot A2), figés avant correction."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from invoice_ai.domain.decision import decide
from invoice_ai.domain.grounding import ground, grounding_issues
from invoice_ai.domain.models import Invoice, RawInvoice, VatLine
from invoice_ai.domain.normalize import (
    document_type,
    normalize,
    operation_category,
    parse_amount,
    vat_on_debits,
)
from invoice_ai.domain.rules import validate
from invoice_ai.export import CSV_COLUMNS, ExportSettings, csv_text, purchase_entries
from tests.test_grounding import doc_of
from tests.test_modele_francais import CTX, codes, french

VALID = date(2026, 6, 15)


def booked(inv: Invoice) -> dict[str, Decimal]:
    """Solde (débit − crédit) par compte."""
    out: dict[str, Decimal] = {}
    for e in purchase_entries(1, inv, ExportSettings(), 1, VALID):
        out[e.account] = out.get(e.account, Decimal(0)) + e.debit - e.credit
    return out


def balanced(inv: Invoice) -> bool:
    entries = purchase_entries(1, inv, ExportSettings(), 1, VALID)
    return sum(e.debit for e in entries) == sum(e.credit for e in entries)


# 1. Acompte compté deux fois dans le FEC ------------------------------------------------------


def test_deposit_then_final_invoice_books_the_purchase_once() -> None:
    deposit = french(
        document_type="prepayment",
        subtotal=Decimal(300),
        tax_amount=Decimal(60),
        total=Decimal(360),
        vat_breakdown=[],
        line_items=[],
        discount=None,
    )
    final = french(
        subtotal=Decimal(1000),
        tax_amount=Decimal(200),
        total=Decimal(1200),
        prepaid=Decimal(360),
        amount_due=Decimal(840),
        vat_breakdown=[],
        line_items=[],
        discount=None,
    )
    first, second = booked(deposit), booked(final)
    assert balanced(deposit) and balanced(final)
    total = {k: first.get(k, Decimal(0)) + second.get(k, Decimal(0)) for k in first | second}
    assert total["607000"] == Decimal(1000)
    assert total["445660"] == Decimal(200)
    assert total.get("409100", Decimal(0)) == 0
    assert total["401000"] == Decimal(-1200)


# 2. Type de document non ancré, avoir silencieux par OCR -------------------------------------


def test_document_type_is_grounded() -> None:
    raw = RawInvoice(document_type="Avoir", invoice_number="FA-1")
    issues = grounding_issues(ground(raw, doc_of("FACTURE\nFA-1")))
    assert ("not_grounded", "document_type") in codes(issues)
    ok = RawInvoice(document_type="Facture", invoice_number="FA-1")
    assert grounding_issues(ground(ok, doc_of("FACTURE\nFA-1"))) == []


def test_every_credit_note_is_confirmed_by_a_human() -> None:
    issues = validate(french(document_type="credit_note", refers_to="FA-1"), CTX)
    assert ("credit_note", None) in codes(issues)
    assert decide(issues).status == "needs_review"


# 3. Faux amis du type de document --------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Facture rectificative annulant l'avoir AV-12", "invoice"),
        ("Facture (remplace l'avoir n° AV-3)", "invoice"),
        ("Credit memo", "credit_note"),
        ("Facture de solde (acompte déduit)", "invoice"),
        ("Facture d'acompte n° 3", "prepayment"),
        ("Facture d'avoir", "credit_note"),
        ("AVOIR sur facture FA-12", "credit_note"),
    ],
)
def test_document_type_follows_the_head_of_the_title(title: str, expected: str) -> None:
    assert document_type(title) == expected


# 4. Le CSV distingue un avoir d'une facture ----------------------------------------------------


def test_csv_shows_type_origin_and_sign_of_a_credit_note() -> None:
    assert {"type", "facture_origine"} <= set(CSV_COLUMNS)
    rows = [
        (1, french()),
        (2, french(document_type="credit_note", refers_to="FA-2026-0001")),
    ]
    text = csv_text(rows, ("id", "type", "facture_origine", "ht", "ttc"))
    assert text.splitlines()[1:] == [
        "1;facture;;300,00;350,00",
        "2;avoir;FA-2026-0001;-300,00;-350,00",
    ]


# 5. Remise ou acompte imprimés avec un signe moins ---------------------------------------------


def test_printed_minus_sign_on_discount_and_deposit_is_not_an_error() -> None:
    raw = RawInvoice(discount="-10,00", prepaid="-100,00", charges="-0,00")
    inv = normalize(raw).invoice
    assert (inv.discount, inv.prepaid) == (Decimal("10.00"), Decimal("100.00"))
    printed = french(prepaid=inv.prepaid, amount_due=Decimal(250), discount=inv.discount)
    assert validate(printed, CTX) == []


def test_negative_credit_note_with_printed_discount_stays_consistent() -> None:
    inv = french(
        document_type="credit_note",
        refers_to="FA-1",
        subtotal=Decimal(-300),
        tax_amount=Decimal(-50),
        total=Decimal(-350),
        vat_breakdown=[
            VatLine(base=Decimal(-200), rate=Decimal(20), amount=Decimal(-40)),
            VatLine(base=Decimal(-100), rate=Decimal(10), amount=Decimal(-10)),
        ],
        line_items=[
            {"description": "a", "quantity": 2, "unit_price": -100, "amount": -200},
            {"description": "b", "quantity": 1, "unit_price": -110, "amount": -110},
        ],
        discount=Decimal(10),
    )
    assert ("line_sum_mismatch", "subtotal") not in codes(validate(inv, CTX))


# 6. Catégorie d'opération et négation ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Livraison de biens (hors prestation de services)", "goods"),
        ("Livraison de biens, service après-vente inclus", "goods"),
        ("Prestation de services sans livraison de biens", "services"),
        ("Biens et services", "mixed"),
    ],
)
def test_negated_category_is_ignored(text: str, expected: str) -> None:
    assert operation_category(text) == expected


# 7. TVA sur les débits : négation locale, mention de TVA exigée --------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Option pour le paiement de la taxe d'après les débits - escompte non pratiqué", True),
        ("TVA sur les débits (option exercée) - No escompte", True),
        ("Débit le 05/07 par prélèvement", None),
        ("Pas d'option pour la TVA sur les débits", False),
        ("VAT on debits", True),
    ],
)
def test_vat_on_debits_negation_is_local(text: str, expected: bool | None) -> None:
    assert vat_on_debits(text) is expected


# 8. « 40 euros » ------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["40 euros", "40,00 euros", "40 Euros", "1 euro"])
def test_amount_written_with_euros_in_words_is_readable(text: str) -> None:
    parsed = parse_amount(text, "fr")
    assert parsed.error is None
    assert parsed.value in (Decimal(40), Decimal(1))


# 9. Approuvée mais refusée à l'export ---------------------------------------------------------


def test_cent_gap_accepted_by_the_rules_is_exported_as_rounding() -> None:
    inv = french(total=Decimal("350.01"))
    assert decide(validate(inv, CTX)).status == "approved"
    entries = purchase_entries(1, inv, ExportSettings(), 1, VALID)
    assert sum(e.debit for e in entries) == sum(e.credit for e in entries)
    assert booked(inv)["401000"] == Decimal("-350.01")
    gap = french(total=Decimal("351.00"))
    assert decide(validate(gap, CTX)).status != "approved"


# 10. Ventilation juste à un centime près ------------------------------------------------------


def test_breakdown_within_a_cent_keeps_one_vat_line_per_rate() -> None:
    inv = french(tax_amount=Decimal("50.01"), total=Decimal("350.01"))
    vat = [
        (e.account_label, e.debit)
        for e in purchase_entries(1, inv, ExportSettings(), 1, VALID)
        if e.account == "445660"
    ]
    assert [label for label, _ in vat] == ["TVA déductible 20 %", "TVA déductible 10 %"]
    assert sum(d for _, d in vat) == Decimal("50.01")
