"""Défauts trouvés par la relecture neuve n° 23 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.api.app import EDITABLE_FIELDS
from invoice_ai.domain.grounding import ground, sign_issues
from invoice_ai.domain.models import RawInvoice
from invoice_ai.domain.normalize import normalize
from invoice_ai.export import MANUAL_ENTRY, ExportSettings, csv_text, exportable
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page

# 1. Signal sur un champ que le réviseur ne peut pas corriger : écarté de l'export --------------

UNEDITABLE_SIGNALS = {
    "deposit_deducted_in_lines",
    "document_type_unconfirmed",
    "deposit_unread",
    "deposit_invoice_probable",
    "prepayment_with_deduction",
    "reverse_charge_unread",
    "reverse_charge_possible",
    "correction_unread",
}
"""Type, acompte, autoliquidation, facture d'origine : absents du formulaire de révision."""


def test_every_uneditable_signal_holds_the_export() -> None:
    assert set(MANUAL_ENTRY) >= UNEDITABLE_SIGNALS


def test_held_fields_are_really_not_editable() -> None:
    editable = {path for path, _, _ in EDITABLE_FIELDS}
    assert not editable & {"document_type", "prepaid", "amount_due", "refers_to", "reverse_charge"}


@pytest.mark.parametrize("code", sorted(UNEDITABLE_SIGNALS))
def test_export_holds_each_signal(code: str) -> None:
    kept, rejected = exportable(
        [(1, plain())], ExportSettings(), plain().invoice_date, issue_codes={1: {code}}
    )
    assert kept == [] and "à la main" in rejected[0]


# 2. Montants négatifs recopiés sans le signe ---------------------------------------------------


def test_negative_total_copied_without_its_sign() -> None:
    raw = RawInvoice(total="540,00")
    document = page("FACTURE N° F-2026-0450\nTotal TTC -540,00 €")
    assert [i.code for i in sign_issues(ground(raw, document), "invoice")] == ["sign_lost"]


def test_credit_note_amounts_without_sign_are_fine() -> None:
    raw = RawInvoice(total="540,00")
    document = page("AVOIR N° AV-1\nTotal TTC -540,00 €")
    assert sign_issues(ground(raw, document), "credit_note") == []


def test_positive_total_has_no_sign_issue() -> None:
    raw = RawInvoice(total="540,00")
    document = page("FACTURE N° F-1\nTotal TTC 540,00 €")
    assert sign_issues(ground(raw, document), "invoice") == []


# 4. CSV d'une facture d'acompte ----------------------------------------------------------------


def test_csv_of_a_prepayment_has_no_expense_nor_vat() -> None:
    inv = plain(document_type="prepayment")
    assert csv_text([(1, inv)], ("ht", "tva", "ttc")).splitlines()[1] == ";;1200,00"


# 5. Mot recopié dans un champ montant ----------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "word"),
    [
        ("prepaid", "Néant"),
        ("discount", "Néant"),
        ("retention", "néant"),
        ("charges", "Offerts"),
        ("tax_amount", "TVA non applicable, art. 293 B du CGI"),
        ("tax_amount", "Exonérée"),
    ],
)
def test_word_in_an_amount_field(field: str, word: str) -> None:
    result = normalize(RawInvoice(language="fr", **{field: word}))
    assert [i.severity for i in result.issues if i.field == field] == ["info"]
    expected = Decimal(0) if field == "tax_amount" else None
    assert getattr(result.invoice, field) == expected


def test_amount_due_nil_is_not_a_zero_balance() -> None:
    result = normalize(RawInvoice(language="fr", amount_due="Néant"))
    assert result.invoice.amount_due is None
