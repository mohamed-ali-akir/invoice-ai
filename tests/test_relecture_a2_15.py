"""Défauts trouvés par la relecture neuve n° 15 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import (
    ground,
    reverse_charge_text_issues,
    title_issues,
    unread_mentions,
)
from invoice_ai.domain.models import Party, RawInvoice, RawParty
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.domain.structured import xml_visible_issues
from tests.test_relecture_a2_4 import booked, plain
from tests.test_relecture_a2_6 import page

FR_VENDOR = Party(name="Dupont SARL", siren="303265045", vat_id="FR40303265045")

# B1. Identifiant repris du texte, imprimé en groupes ------------------------------------------


@pytest.mark.parametrize(
    ("printed", "path"),
    [
        ("IBAN : FR14 2004 1010 0505 0001 3M02 606", "vendor.iban"),
        ("N° TVA : FR 40 303 265 045", "vendor.vat_id"),
    ],
)
def test_identifier_printed_in_groups_is_grounded(printed: str, path: str) -> None:
    document = page(f"FACTURE N° FA-1\nDupont SARL\n{printed}\nTotal TTC 1 200,00")
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Dupont SARL")), document.text)
    evidence = ground(raw, document)[path]
    assert evidence.match >= 0.99


# M1. Débours après le TTC, TVA sans taux -------------------------------------------------------


def test_disbursements_after_the_total_without_a_rate() -> None:
    inv = plain(
        subtotal=Decimal(1500),
        tax_rate=None,
        tax_amount=Decimal(300),
        total=Decimal(1800),
        disbursements=Decimal("60.22"),
        vendor=FR_VENDOR,
    )
    accounts = booked(inv)
    assert accounts["401000"] == Decimal("-1860.22")
    assert sum(v for k, v in accounts.items() if k.startswith("6")) == Decimal("1560.22")


# M2. Article 138 ou 262 ter hors contexte fiscal ----------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Conformément à l'art. 138 de nos conditions générales",
        "Siège : 12, 262 ter rue de la Paix, 75002 Paris",
    ],
)
def test_article_numbers_outside_tax_context_are_not_reverse_charge(line: str) -> None:
    assert reverse_charge_text_issues(None, page(f"FACTURE N° FA-1\n{line}")) == []


@pytest.mark.parametrize(
    "line",
    [
        "Exonération de TVA, art. 262 ter I du CGI",
        "Exonération - article 138 de la directive 2006/112/CE",
    ],
)
def test_article_numbers_in_tax_context_are_still_reverse_charge(line: str) -> None:
    issues = reverse_charge_text_issues(None, page(f"FACTURE N° FA-1\n{line}"))
    assert [i.code for i in issues] == ["reverse_charge_unread"]


# M3. Conditions d'acompte au-dessus du titre ---------------------------------------------------


def test_deposit_terms_above_the_title_are_not_a_deposit_invoice() -> None:
    document = page("Dupont SARL\nRèglement : acompte 30 % à la commande\nFACTURE N° FA-1")
    assert title_issues("invoice", document) == []
    deposit = page("Dupont SARL\nFACTURE D'ACOMPTE 30 %\nN° AC-1")
    assert [i.code for i in title_issues("invoice", deposit)] == ["document_type_unconfirmed"]


# M4. Total « TVA incluse » sur la page d'un Factur-X ------------------------------------------


@pytest.mark.parametrize(
    "label", ["Montant total TVA incluse", "Total incl. VAT", "Total TVA comprise"]
)
def test_total_including_vat_label_is_the_total(label: str) -> None:
    text = f"FACTURE N° FA-1\nTotal HT 1 000,00 €\nTVA 20 % 200,00 €\n{label} 1 200,00 €"
    assert [i.code for i in xml_visible_issues(plain(), text) if i.field == "total"] == []


# M5. Retenue de garantie lue, net à payer non lu -----------------------------------------------


def test_retention_explains_the_amount_due() -> None:
    inv = plain(subtotal=Decimal(10000), tax_amount=Decimal(2000), total=Decimal(12000))
    inv = inv.model_copy(update={"retention": Decimal(600)})
    text = "Total TTC 12 000,00 €\nRetenue de garantie 5 % 600,00 €\nNet à payer 11 400,00 €"
    assert unread_mentions(inv, page(text)) == []


# M6. IBAN du client sur une facture prélevée ---------------------------------------------------


def test_customer_iban_for_direct_debit_is_not_the_vendor_one() -> None:
    text = "Montant prélevé le 05/12/2026 sur votre compte IBAN FR76 3000 6000 0112 3456 7890 189"
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Orange")), text)
    assert raw.vendor.iban is None
