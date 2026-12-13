"""Défauts trouvés par la relecture neuve n° 24 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import unread_mentions
from invoice_ai.domain.models import LineItem
from invoice_ai.domain.normalize import REVERSE_CHARGE, REVERSE_CHARGE_TEXT
from invoice_ai.domain.rules import validate
from invoice_ai.export import MANUAL_ENTRY
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page

TTC_ONLY = {"subtotal": None, "tax_amount": None, "total": Decimal(600)}

# B1. TVA écrite, non lue -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Taux Base HT TVA TTC\n20 % 500,00 100,00 600,00",
        "Total TTC 600,00\ndont TVA : 100,00",
        "TVA (taxe sur la valeur ajoutée) au taux de 20 % : 100,00",
    ],
)
def test_vat_written_in_other_layouts(text: str) -> None:
    inv = plain(**TTC_ONLY)
    found = [i.code for i in unread_mentions(inv, page(f"FACTURE N° 1\n{text}"))]
    assert "tax_unread" in found


def test_rate_read_without_vat_amount_is_a_rule() -> None:
    inv = plain(subtotal=None, tax_amount=None, tax_rate=Decimal(20), total=Decimal(600))
    assert ("tax_amount_missing", "tax_amount") in codes(validate(inv, CTX))


def test_zero_rate_without_amount_is_fine() -> None:
    inv = plain(tax_amount=None, tax_rate=Decimal(0), subtotal=Decimal(1000), total=Decimal(1000))
    assert ("tax_amount_missing", "tax_amount") not in codes(validate(inv, CTX))


# B2. Acompte déduit sur la page, non lu --------------------------------------------------------


@pytest.mark.parametrize(
    ("deposit", "due"),
    [
        ("Acompte : 180,00", "Montant à payer 420,00"),
        ("Acompte -180,00", "À payer 420,00"),
        ("Acompte du 15/11/2026 -180,00", "Montant à régler 420,00"),
    ],
)
def test_deposit_with_bare_labels(deposit: str, due: str) -> None:
    text = f"FACTURE N° 1\nTotal TTC 600,00\n{deposit}\n{due}"
    inv = plain(subtotal=Decimal(500), tax_amount=Decimal(100), total=Decimal(600))
    assert "deposit_unread" in [i.code for i in unread_mentions(inv, page(text))]


def test_deposit_percentage_clause_stays_quiet() -> None:
    text = "FACTURE N° 1\nTotal TTC 600,00\nAcompte de 30 % à la commande"
    assert (
        unread_mentions(
            plain(subtotal=Decimal(500), tax_amount=Decimal(100), total=Decimal(600)), page(text)
        )
        == []
    )


@pytest.mark.parametrize("line", ["Acompte HT -300,00", "À déduire acompte du 12/10/2026 -300,00"])
def test_deposit_read_as_a_discount(line: str) -> None:
    inv = plain(
        subtotal=Decimal(1000),
        discount=Decimal(300),
        tax_amount=Decimal(140),
        total=Decimal(840),
    )
    text = f"FACTURE N° 1\nTotal HT 1 000,00\n{line}\nTVA 20 % 140,00\nTotal TTC 840,00"
    assert ("deposit_deducted_in_lines", "discount") in [
        (i.code, i.field) for i in unread_mentions(inv, page(text))
    ]


# B3. « TVA due par le preneur » ----------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["TVA due par le preneur", "Autoliquidation - TVA due par le preneur (art. 283-2 nonies)"],
)
def test_tax_due_by_the_customer_is_reverse_charge(text: str) -> None:
    assert REVERSE_CHARGE.search(text)
    assert REVERSE_CHARGE_TEXT.search(text)


# B4. Hôtel avec taxe de séjour -----------------------------------------------------------------


def test_hotel_lines_including_the_tourist_tax() -> None:
    inv = plain(
        subtotal=Decimal("203.64"),
        tax_amount=Decimal("20.36"),
        tax_rate=Decimal(10),
        total=Decimal("227.30"),
        disbursements=Decimal("3.30"),
        line_items=[
            LineItem(description="Nuitée", amount=Decimal("224.00")),
            LineItem(description="Taxe de séjour", amount=Decimal("3.30")),
        ],
    )
    assert ("line_sum_mismatch", "subtotal") not in codes(validate(inv, CTX))


# M1. PU HT et total TTC par ligne --------------------------------------------------------------


def test_unit_price_excl_vat_and_line_total_incl_vat() -> None:
    inv = plain(
        subtotal=Decimal(40),
        tax_amount=Decimal(8),
        tax_rate=Decimal(20),
        total=Decimal(48),
        line_items=[
            LineItem(
                description="Stylos", quantity=Decimal(5), unit_price=Decimal(4), amount=Decimal(24)
            ),
            LineItem(
                description="Cahiers",
                quantity=Decimal(4),
                unit_price=Decimal(5),
                amount=Decimal(24),
            ),
        ],
    )
    found = codes(validate(inv, CTX))
    assert ("line_amount_mismatch", "line_items.0.amount") not in found
    assert ("line_amount_mismatch", "line_items.1.amount") not in found


# M2. Avoir déduit lu comme acompte -------------------------------------------------------------


def test_credit_note_deducted_read_as_deposit() -> None:
    inv = plain(prepaid=Decimal(100), amount_due=Decimal(1100))
    text = "FACTURE N° 1\nTotal TTC 1 200,00\nAvoir AV-12 déduit -100,00\nNet à payer 1 100,00"
    assert "credit_note_as_deposit" in [i.code for i in unread_mentions(inv, page(text))]
    assert "credit_note_as_deposit" in MANUAL_ENTRY


def test_real_deposit_stays_quiet() -> None:
    inv = plain(prepaid=Decimal(100), amount_due=Decimal(1100))
    text = "FACTURE N° 1\nTotal TTC 1 200,00\nAcompte versé -100,00\nNet à payer 1 100,00"
    assert unread_mentions(inv, page(text)) == []


# M3. Rectificatives écrites autrement ----------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Cette facture remplace la facture n° FA-2026-0007",
        "Rectificatif de la facture FA-2026-0007",
        "En remplacement de la facture FA-2026-0007",
    ],
)
def test_other_corrective_wordings(line: str) -> None:
    text = f"FACTURE N° FA-2026-0019\n{line}\nTotal TTC 1 200,00"
    assert "correction_unread" in [i.code for i in unread_mentions(plain(), page(text))]
