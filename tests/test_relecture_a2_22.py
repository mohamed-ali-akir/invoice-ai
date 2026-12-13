"""Défauts trouvés par la relecture neuve n° 22 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import ground
from invoice_ai.domain.models import Party, RawInvoice, RawParty
from invoice_ai.domain.normalize import document_type
from invoice_ai.domain.rules import validate
from invoice_ai.export import csv_text
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page

# 1. « Facture n° X - Acompte déduit » ----------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "FACTURE N° FA-2026-0412 - Acompte déduit",
        "Facture n° 12 : acompte versé déduit",
        "FACTURE N° 12 – ACOMPTES DÉDUITS",
        "Facture - acompte déduit",
    ],
)
def test_balance_invoice_title_with_deposit_deducted(title: str) -> None:
    assert document_type(title) == "invoice"


@pytest.mark.parametrize("title", ["Facture d'acompte n° 3", "FACTURE - ACOMPTE N° 2"])
def test_deposit_invoice_titles_are_unchanged(title: str) -> None:
    assert document_type(title) == "prepayment"


def test_prepayment_with_a_deduction_goes_to_review() -> None:
    inv = plain(
        document_type="prepayment",
        subtotal=Decimal(10000),
        tax_amount=Decimal(2000),
        total=Decimal(12000),
        prepaid=Decimal(3600),
        amount_due=Decimal(8400),
    )
    assert ("prepayment_with_deduction", "document_type") in codes(validate(inv, CTX))


def test_plain_prepayment_stays_quiet() -> None:
    inv = plain(document_type="prepayment")
    assert ("prepayment_with_deduction", "document_type") not in codes(validate(inv, CTX))


# 2. SIREN pris dans un SIRET ou un n° de TVA imprimé -------------------------------------------


@pytest.mark.parametrize("printed", ["SIRET 41234567000019", "TVA FR96412345670"])
def test_siren_inside_a_printed_siret_or_vat_number(printed: str) -> None:
    raw = RawInvoice(vendor=RawParty(name="Dupont", siren="412345670"))
    evidence = ground(raw, page(f"FACTURE N° FA-1\n{printed}"))["vendor.siren"]
    assert evidence.match == 1.0


def test_siren_absent_from_the_page_is_not_grounded() -> None:
    raw = RawInvoice(vendor=RawParty(name="Dupont", siren="412345670"))
    evidence = ground(raw, page("FACTURE N° FA-1\nSIRET 73282932000074"))["vendor.siren"]
    assert evidence.match < 1.0


# 3. TVA étrangère dans le CSV ------------------------------------------------------------------


def test_csv_puts_foreign_vat_in_the_expense() -> None:
    inv = plain(
        vendor=Party(name="Hotel Adler GmbH", vat_id="DE136695976"),
        subtotal=Decimal(200),
        tax_amount=Decimal(14),
        tax_rate=Decimal(7),
        total=Decimal(214),
    )
    assert csv_text([(1, inv)], ("ht", "tva", "ttc")).splitlines()[1] == "214,00;0,00;214,00"


# 4. Débours dans le CSV ------------------------------------------------------------------------


def test_csv_disbursements_inside_the_subtotal() -> None:
    inv = plain(
        subtotal=Decimal(1050),
        tax_amount=Decimal(200),
        total=Decimal(1250),
        disbursements=Decimal(50),
    )
    line = csv_text([(1, inv)], ("ht", "tva", "debours", "ttc")).splitlines()[1]
    assert line == "1000,00;200,00;50,00;1250,00"


def test_csv_disbursements_after_the_total() -> None:
    inv = plain(disbursements=Decimal(50), amount_due=Decimal(1250))
    line = csv_text([(1, inv)], ("ht", "tva", "debours", "ttc")).splitlines()[1]
    assert line == "1000,00;200,00;50,00;1250,00"
