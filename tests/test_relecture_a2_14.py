"""Défauts trouvés par la relecture neuve n° 14 (lot A2), figés avant correction."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import title_issues, unread_mentions
from invoice_ai.domain.models import Party, RawInvoice, RawParty
from invoice_ai.domain.normalize import document_type, parse_date
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.domain.rules import validate
from invoice_ai.domain.structured import xml_visible_issues
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import booked, plain
from tests.test_relecture_a2_6 import page

FR_VENDOR = Party(name="Dupont SARL", siren="303265045", vat_id="FR40303265045")

# B1. Débours écrits après le Total TTC ---------------------------------------------------------


def test_disbursements_after_the_total_are_owed_on_top() -> None:
    inv = plain(disbursements=Decimal(50), vendor=FR_VENDOR)
    assert ("total_mismatch", "total") not in codes(validate(inv, CTX))
    accounts = booked(inv)
    assert sum(accounts.values()) == 0
    assert accounts["401000"] == Decimal(-1250)
    assert accounts["445660"] == Decimal(200)
    assert sum(v for k, v in accounts.items() if k.startswith("6")) == Decimal(1050)


def test_amount_due_with_disbursements_after_the_total() -> None:
    inv = plain(disbursements=Decimal(50), amount_due=Decimal(1250), vendor=FR_VENDOR)
    assert ("amount_due_mismatch", "amount_due") not in codes(validate(inv, CTX))


def test_total_to_pay_label_with_disbursements_is_not_a_deposit() -> None:
    inv = plain(disbursements=Decimal(50), vendor=FR_VENDOR)
    text = "Total TTC 1 200,00 €\nDébours 50,00 €\nNet à payer 1 250,00 €"
    assert unread_mentions(inv, page(text)) == []


def test_disbursements_included_in_the_subtotal_still_booked_apart() -> None:
    inv = plain(
        subtotal=Decimal(1050), disbursements=Decimal(50), total=Decimal(1250), vendor=FR_VENDOR
    )
    accounts = booked(inv)
    assert accounts["401000"] == Decimal(-1250)
    assert sum(v for k, v in accounts.items() if k.startswith("6")) == Decimal(1050)


# B2. Fournisseur hors UE sans TVA, ni identifiant français -------------------------------------


def test_foreign_saas_without_vat_or_french_id_goes_to_review() -> None:
    inv = plain(
        language="en",
        subtotal=Decimal(24),
        tax_rate=None,
        tax_amount=None,
        total=Decimal(24),
        vendor=Party(name="Acme Cloud Inc."),
        customer=Party(name="Martin SAS", vat_id="FR03552081317"),
    )
    assert ("reverse_charge_possible", "reverse_charge") in codes(validate(inv, CTX))


def test_french_vendor_without_vat_is_not_flagged() -> None:
    inv = plain(subtotal=Decimal(500), tax_rate=None, tax_amount=None, total=Decimal(500))
    inv = inv.model_copy(update={"vendor": Party(name="Durand EI", siret="30326504500011")})
    assert ("reverse_charge_possible", "reverse_charge") not in codes(validate(inv, CTX))


def test_customer_block_vat_number_is_not_the_vendor_one() -> None:
    text = "Acme Cloud Inc.\n1 Market St, San Francisco\nBill to:\nMartin SAS\nVAT: FR03552081317"
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Acme Cloud Inc.")), text)
    assert raw.vendor.vat_id is None
    text = "Facturé à :\nMartin SAS\nN° TVA : FR03552081317\n\nDupont SARL - TVA FR40303265045"
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Dupont SARL")), text)
    assert raw.vendor.vat_id == "FR40303265045"


# B3. Clause de CGV sur les acomptes ------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Les acomptes versés restent acquis au vendeur en cas d'annulation.",
        "Acompte versé non remboursable.",
        "Acompte versé : 0 €",
    ],
)
def test_terms_about_deposits_are_not_a_deposit(line: str) -> None:
    text = f"FACTURE N° FA-1\nTotal TTC 1 200,00 €\n{line}"
    assert unread_mentions(plain(), page(text)) == []


def test_deposit_with_its_amount_is_still_flagged() -> None:
    text = "Total TTC 1 200,00 €\nAcompte versé le 01/10/2026 : 300,00 €"
    assert [i.code for i in unread_mentions(plain(), page(text))] == ["deposit_unread"]


# B4. Totaux du PDF en tableau ------------------------------------------------------------------


def test_totals_table_with_amounts_on_the_next_line() -> None:
    text = "FACTURE N° FA-1\nTotal HT Total TVA Total TTC\n1 000,00 € 200,00 € 1 200,00 €"
    assert [i.code for i in xml_visible_issues(plain(), text) if i.field == "total"] == []
    wrong = "FACTURE N° FA-1\nTotal HT Total TVA Total TTC\n1 000,00 € 200,00 € 1 500,00 €"
    assert "xml_visible_mismatch" in [i.code for i in xml_visible_issues(plain(), wrong)]


# M1. Le verbe « avoir » ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line", ["Merci de nous avoir choisis !", "Pour avoir le détail, connectez-vous"]
)
def test_verb_avoir_above_the_title_is_not_a_credit_note(line: str) -> None:
    assert title_issues("invoice", page(f"Dupont SARL\n{line}\nFACTURE N° FA-1")) == []
    assert document_type("AVOIR N° AV-3") == "credit_note"
    assert document_type("Avoir sur facture FA-12") == "credit_note"


# M3. Date à points -----------------------------------------------------------------------------


def test_dotted_date_is_day_first_even_in_english() -> None:
    parsed = parse_date("02.12.2026", "en", "EUR")
    assert parsed.value == date(2026, 12, 2)
    assert not parsed.ambiguous
