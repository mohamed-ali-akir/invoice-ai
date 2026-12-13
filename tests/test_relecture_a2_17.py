"""Défauts trouvés par la relecture neuve n° 17 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import (
    currency_issues,
    ground,
    label_issues,
    title_issues,
)
from invoice_ai.domain.models import Party, RawInvoice, RawLineItem, RawParty
from invoice_ai.domain.normalize import normalize, parse_rate, vat_on_debits
from invoice_ai.domain.rules import validate
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import booked, plain
from tests.test_relecture_a2_6 import page

FR_VENDOR = Party(name="Transit SARL", siren="303265045", vat_id="FR40303265045")

# 1. Débours après le TTC avec frais ou remise globale -----------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"subtotal": Decimal(900), "charges": Decimal(20)},
        {"subtotal": Decimal(880), "charges": Decimal(20)},
        {"subtotal": Decimal(900), "discount": Decimal(100)},
    ],
)
def test_disbursements_after_the_total_with_charges_or_discount(
    changes: dict[str, Decimal],
) -> None:
    inv = plain(
        tax_amount=Decimal(180),
        total=Decimal(1080),
        disbursements=Decimal(50),
        vendor=FR_VENDOR,
        **changes,
    )
    accounts = booked(inv)
    assert accounts["401000"] == Decimal(-1130)
    assert accounts["445660"] == Decimal(180)
    assert sum(v for k, v in accounts.items() if k.startswith("6")) == Decimal(950)


# 2. Étiquettes de total ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Date d'échéance : 03/01/2027 Montant TTC 1 800,00 €",
        "Date d'échéance : 03/01/2027 Montant à régler 1 800,00 €",
        "Date d'échéance : 03/01/2027 TTC 1 800,00 €",
        "HT : 1 500,00 € TVA : 300,00 € TTC : 1 800,00 €",
        "Montant HT 1 500,00 € TVA 300,00 € Montant TTC 1 800,00 €",
        "Échéance 03/01/2027 A payer 1 800,00 €",
    ],
)
def test_total_labels(line: str) -> None:
    raw = RawInvoice(total="1 800,00 €")
    document = page(f"FACTURE N° FA-1\n{line}")
    issues = label_issues(ground(raw, document), document)
    assert [(i.code, i.field) for i in issues] == []


# 3. Échéance écrite en conditions --------------------------------------------------------------


@pytest.mark.parametrize(
    "terms",
    ["à réception", "Paiement comptant", "30 jours fin de mois", "45 jours", "Upon receipt"],
)
def test_due_date_written_as_terms(terms: str) -> None:
    result = normalize(RawInvoice(language="fr", due_date=terms))
    assert result.invoice.due_date is None
    assert [(i.code, i.severity) for i in result.issues] == [("due_date_terms", "info")]


def test_unreadable_due_date_is_still_an_error() -> None:
    result = normalize(RawInvoice(language="fr", due_date="31/13/2026"))
    assert [i.code for i in result.issues] == ["unparseable_date"]


# 4. Quantités ou prix à 3 décimales ------------------------------------------------------------


def test_three_decimal_quantity_and_price_confirmed_by_the_line_amount() -> None:
    raw = RawInvoice(
        language="fr",
        line_items=[
            RawLineItem(
                description="Carrelage", quantity="12,500", unit_price="32,00", amount="400,00"
            ),
            RawLineItem(
                description="Gazole", quantity="45,320", unit_price="1,859", amount="84,25"
            ),
        ],
    )
    result = normalize(raw)
    assert [i.code for i in result.issues] == []
    assert result.invoice.line_items[0].quantity == Decimal("12.500")


def test_three_decimal_quantity_not_confirmed_stays_ambiguous() -> None:
    raw = RawInvoice(
        language="fr",
        line_items=[
            RawLineItem(description="X", quantity="1,500", unit_price="2,00", amount="9,00")
        ],
    )
    assert "ambiguous_amount" in [i.code for i in normalize(raw).issues]


# 5. Débours compris dans le Total HT, taux unique ----------------------------------------------


def test_disbursements_in_the_subtotal_with_a_single_rate() -> None:
    inv = plain(
        subtotal=Decimal(1050), disbursements=Decimal(50), total=Decimal(1250), vendor=FR_VENDOR
    )
    assert ("tax_rate_mismatch", "tax_amount") not in codes(validate(inv, CTX))


# 6. Référence à une facture pro forma ----------------------------------------------------------


def test_reference_to_a_pro_forma_does_not_override_the_title() -> None:
    document = page(
        "Machines SA\nFACTURE N° F-2026-0778\n"
        "Suivant votre commande n° 4512 et notre facture pro forma n° PF-0331"
    )
    assert title_issues("invoice", document) == []
    assert [
        i.code for i in title_issues("invoice", page("Machines SA\nFACTURE PRO FORMA N° 3"))
    ] == ["document_type_unconfirmed"]


# 7. Facture française sans symbole de devise ---------------------------------------------------


def test_french_vendor_without_currency_is_in_euros() -> None:
    raw = RawInvoice(
        language="fr", vendor=RawParty(name="Dupont", siren="303265045"), total="120,00"
    )
    result = normalize(raw)
    assert result.invoice.currency == "EUR"
    assert [(i.code, i.severity) for i in result.issues] == [("currency_assumed", "info")]
    assert currency_issues("EUR", page("FACTURE N° 1\nTotal TTC 120,00")) == []
    assert [i.code for i in currency_issues("EUR", page("Total 120.00 £"))] == [
        "currency_not_grounded"
    ]


def test_rare_readings() -> None:
    assert vat_on_debits("Paiement de la TVA sur les débits : non") is False
    assert parse_rate("T1 20%").value == Decimal(20)
