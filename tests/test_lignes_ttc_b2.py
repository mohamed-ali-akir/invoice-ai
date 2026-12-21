"""Lignes « PU HT, Total TTC » : ce que la tolérance ne doit pas laisser passer, ni refuser.

Seconde relecture de la PR 69 : une ligne juste en TTC était reconnue à n'importe quel taux légal,
sans regarder ceux de la facture. Chaque page passe par le vrai `process_document`, avec une lecture
fixée d'avance.
"""

from __future__ import annotations

import random
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import pytest

from invoice_ai.domain.models import Invoice, LineItem, RawInvoice
from invoice_ai.domain.rules import RuleContext, line_gap
from invoice_ai.pipeline import process_document
from tests.test_banc_rangees import CENT
from tests.test_prix_rangee_b2 import document

D = Decimal
Line = tuple[str, str | None, str | None, str | None, str]
"""Désignation, quantité, prix unitaire, remise, montant."""
Totals = dict[str, str]

HEAD = """Bureau Direct SARL
12 rue des Lilas 69003 Lyon
SIREN 404 833 048
FACTURE
N° de facture : FA-2026-0112
Date : 12/12/2026
Client : Dupont Industrie SAS
"""


def exempt(total: str) -> Totals:
    return {"subtotal": total, "total": total}


def taxed(subtotal: str, rate: str, tax: str, total: str, **more: str) -> Totals:
    return {"subtotal": subtotal, "tax_rate": rate, "tax_amount": tax, "total": total} | more


def outcome(rows: str, lines: list[Line], totals: Totals) -> tuple[str, list[str], list[Line]]:
    """Statut, constats bloquants et lignes gardées pour cette page et cette lecture."""
    names = ("description", "quantity", "unit_price", "discount", "amount")
    english = "Subtotal" in rows
    raw = RawInvoice.model_validate(
        {
            "language": "en" if english else "fr",
            "document_type": "Invoice" if english else "Facture",
            "invoice_number": "FA-2026-0112",
            "invoice_date": "12/12/2026",
            "currency": "$" if english else "€",
            "vendor": {"name": "Bureau Direct SARL", "siren": "404 833 048"},
            "customer": {"name": "Dupont Industrie SAS"},
            "line_items": [dict(zip(names, line, strict=True)) for line in lines],
        }
        | totals
    )

    class Fixed:
        def extract(self, _: object) -> RawInvoice:
            return raw

    page = document(HEAD + rows)
    result = process_document(
        Path("facture.png"),
        loader=lambda _: page,
        extractor=Fixed(),
        context=RuleContext(today=date(2026, 12, 15)),
    )
    codes = [i.code for i in result.issues if i.severity != "info"]
    kept = [
        (x.description or "", *(None if v is None else str(v.normalize()) for v in
                                (x.quantity, x.unit_price, x.discount)), str(x.amount))
        for x in result.invoice.line_items
    ]  # fmt: skip
    return result.status, codes, kept  # type: ignore[return-value]


# --- Une valeur fausse est corrigée d'après la rangée, ou la facture part en relecture ----------

SITE = """Développement site vitrine 3 500,00 € 1 500,00 €
Astreinte week-end 2 600,00 € 1 200,00 €
Total HT 2 700,00 €
TVA non applicable, art. 293 B du CGI
Total à payer 2 700,00 €
"""
COACHING = """Séance de coaching 10 60,00 € 600,00 €
Atelier collectif 12 90,00 € 1 080,00 €
Total HT 1 680,00 €
TVA non applicable, art. 293 B du CGI
Total à payer 1 680,00 €
"""
REPAS = """Menu du jour 12 50,00 € 600,00 €
Boisson 10 6,00 € 60,00 €
Total HT 550,00 €
TVA 20 % 110,00 €
Total TTC 660,00 €
"""
ECRANS = """Écran 27 pouces 2 250,00 € 20 % 600,00 €
Clavier sans fil 3 40,00 € 20 % 144,00 €
Total HT 620,00 €
TVA 20 % 124,00 €
Total TTC 744,00 €
"""
SACHETS = """Sachets kraft 1000 0,35 € 20 % 420,00 €
Étiquettes 500 0,10 € 20 % 60,00 €
Total HT 400,00 €
TVA 20 % 80,00 €
Total TTC 480,00 €
"""
RETOUR = """Écran 27 pouces 3 250,00 € 20 % 900,00 €
Retour écran 24 pouces -2 150,00 € 20 % -360,00 €
Total HT 450,00 €
TVA 20 % 90,00 €
Total TTC 540,00 €
"""
BORDEAUX = """{} Bordeaux rouge 2019 carton de 6 {} 20 % 750,00 €
{} Bordeaux rouge 2020 carton de 6 {} 20 % 313,20 €
Total HT 886,00 €
TVA 20 % 177,20 €
Total TTC 1 063,20 €
"""
VIN = ("Bordeaux rouge 2019 carton de 6", "Bordeaux rouge 2020 carton de 6")
VIN_TTC = taxed("886,00", "20 %", "177,20", "1 063,20")

FAUSSES: dict[str, tuple[str, list[Line], Totals, int, tuple[str, str]]] = {
    # page, lecture, totaux, ligne fausse, (quantité, prix) imprimés
    "franchise, prix du dessus": (
        SITE,
        [
            ("Développement site vitrine", "3", "500,00", None, "1 500,00"),
            ("Astreinte week-end", "2", "500,00", None, "1 200,00"),
        ],
        exempt("2 700,00"),
        1,
        ("2", "6E+2"),
    ),
    "franchise, quantité du dessus": (
        COACHING,
        [
            ("Séance de coaching", "10", "60,00", None, "600,00"),
            ("Atelier collectif", "10", "90,00", None, "1 080,00"),
        ],
        exempt("1 680,00"),
        1,
        ("12", "9E+1"),
    ),
    "tout en TTC, quantité du dessous": (
        REPAS,
        [
            ("Menu du jour", "10", "50,00", None, "600,00"),
            ("Boisson", "10", "6,00", None, "60,00"),
        ],
        taxed("550,00", "20 %", "110,00", "660,00"),
        0,
        ("12", "5E+1"),
    ),
    "petit prix, grande quantité": (
        SACHETS,
        [
            ("Sachets kraft", "1000", "0,38", None, "420,00"),
            ("Étiquettes", "500", "0,10", None, "60,00"),
        ],
        taxed("400,00", "20 %", "80,00", "480,00"),
        0,
        ("1E+3", "0.35"),
    ),
    "signe de la quantité perdu": (
        RETOUR,
        [
            ("Écran 27 pouces", "3", "250,00", None, "900,00"),
            ("Retour écran 24 pouces", "2", "150,00", None, "-360,00"),
        ],
        taxed("450,00", "20 %", "90,00", "540,00"),
        1,
        ("-2", "1.5E+2"),
    ),
    "quantité en tête, « carton de 6 »": (
        BORDEAUX.format(5, "125,00 €", 2, "130,50 €"),
        [(VIN[0], "5", "130,50", None, "750,00"), (VIN[1], "2", "130,50", None, "313,20")],
        VIN_TTC,
        0,
        ("5", "1.25E+2"),
    ),
    "prix avant la quantité, « carton de 6 »": (
        BORDEAUX.format("", "125,00 € 5", "", "130,50 € 2"),
        [(VIN[0], "5", "130,50", None, "750,00"), (VIN[1], "2", "130,50", None, "313,20")],
        VIN_TTC,
        0,
        ("5", "1.25E+2"),
    ),
    "quantité et prix non lus, « carton de 6 »": (
        BORDEAUX.format(5, "125,00 €", 2, "130,50 €"),
        [(VIN[0], None, None, None, "750,00"), (VIN[1], "2", "130,50", None, "313,20")],
        VIN_TTC,
        0,
        ("5", "1.25E+2"),
    ),
}


@pytest.mark.parametrize("name", FAUSSES)
def test_a_wrong_line_is_repaired_or_reviewed(name: str) -> None:
    rows, lines, totals, wrong, right = FAUSSES[name]
    status, codes, kept = outcome(rows, lines, totals)
    read = kept[wrong][1:3]
    assert status == "needs_review" or read in (right, (None, None)), (kept[wrong], codes)


def test_an_american_invoice_without_tax_keeps_the_price_of_its_row() -> None:
    rows = """Consulting days 10 1,200.00 12,000.00
On-site support 3 1,000.00 3,000.00
Subtotal 15,000.00
Total due 15,000.00
"""
    lines: list[Line] = [
        ("Consulting days", "10", "1,000.00", None, "12,000.00"),
        ("On-site support", "3", "1,000.00", None, "3,000.00"),
    ]
    _, codes, kept = outcome(rows, lines, exempt("15,000.00"))
    assert "line_amount_mismatch" in codes or kept[0][1:3] == ("1E+1", "1.2E+3"), kept


@pytest.mark.parametrize("discount", ["20 %", "100,00"])
def test_a_discount_that_is_not_printed_never_passes(discount: str) -> None:
    lines: list[Line] = [
        ("Écran 27 pouces", "2", "250,00", discount, "600,00"),
        ("Clavier sans fil", "3", "40,00", None, "144,00"),
    ]
    status, codes, kept = outcome(ECRANS, lines, taxed("620,00", "20 %", "124,00", "744,00"))
    assert kept[0][3] is None or status == "needs_review", (kept[0], codes)


# --- Une facture juste, bien lue, est approuvée telle quelle ------------------------------------

JUSTES: dict[str, tuple[str, list[Line], Totals]] = {
    "prix TTC de référence": (
        """Ramette papier recyclé 5 8,38 € 20 % 10,05 € 50,25 €
Classeur à levier 2 2,50 € 20 % 3,00 € 6,00 €
Total HT 46,88 €
TVA 20 % 9,37 €
Total TTC 56,25 €
""",
        [
            ("Ramette papier recyclé", "5", "8,38", None, "50,25"),
            ("Classeur à levier", "2", "2,50", None, "6,00"),
        ],
        taxed("46,88", "20 %", "9,37", "56,25"),
    ),
    "arrondi commercial": (
        """Plateau-repas réunion 8 12,35 € 10 % 13,59 € 108,72 €
Café et thé 2 10,00 € 10 % 11,00 € 22,00 €
Total HT 118,84 €
TVA 10 % 11,88 €
Total TTC 130,72 €
""",
        [
            ("Plateau-repas réunion", "8", "12,35", None, "108,72"),
            ("Café et thé", "2", "10,00", None, "22,00"),
        ],
        taxed("118,84", "10 %", "11,88", "130,72"),
    ),
    "taxe de séjour en pied": (
        """Chambre double 2 100,00 € 10 % 110,00 € 220,00 €
Petit-déjeuner 4 10,00 € 10 % 11,00 € 44,00 €
Total HT 240,00 €
TVA 10 % 24,00 €
Taxe de séjour 3,30 €
Total TTC 267,30 €
""",
        [
            ("Chambre double", "2", "100,00", None, "220,00"),
            ("Petit-déjeuner", "4", "10,00", None, "44,00"),
        ],
        taxed("240,00", "10 %", "24,00", "267,30", disbursements="3,30"),
    ),
    "prix net arrondi après remise": (
        """Gants nitrile 50 2,73 € 20 % 2,18 € 109,00 €
Escabeau 3 marches 1 40,00 € 20 % 32,00 € 32,00 €
Total HT 141,00 €
TVA 20 % 28,20 €
Total TTC 169,20 €
""",
        [
            ("Gants nitrile", "50", "2,73", "20 %", "109,00"),
            ("Escabeau 3 marches", "1", "40,00", "20 %", "32,00"),
        ],
        taxed("141,00", "20 %", "28,20", "169,20"),
    ),
    "taux non lu, déduit des totaux": (
        ECRANS,
        [
            ("Écran 27 pouces", "2", "250,00", None, "600,00"),
            ("Clavier sans fil", "3", "40,00", None, "144,00"),
        ],
        {"subtotal": "620,00", "tax_amount": "124,00", "total": "744,00"},
    ),
}


@pytest.mark.parametrize("name", JUSTES)
def test_a_right_reading_is_approved_as_it_is(name: str) -> None:
    rows, lines, totals = JUSTES[name]
    status, codes, kept = outcome(rows, lines, totals)
    assert (status, codes) == ("approved", [])
    for line, row in zip(lines, kept, strict=True):
        assert [D(x) for x in row[1:3] if x] == [D(x.replace(",", ".")) for x in line[1:3] if x], (
            row
        )


def test_foreign_vat_lines_are_right_too() -> None:
    rows = """Perceuse sans fil 2 100,00 € 19 % 119,00 € 238,00 €
Coffret embouts 1 20,00 € 19 % 23,80 € 23,80 €
Total HT 220,00 €
TVA 19 % 41,80 €
Total TTC 261,80 €
"""
    lines: list[Line] = [
        ("Perceuse sans fil", "2", "100,00", None, "238,00"),
        ("Coffret embouts", "1", "20,00", None, "23,80"),
    ]
    _, codes, _ = outcome(rows, lines, taxed("220,00", "19 %", "41,80", "261,80"))
    assert "line_amount_mismatch" not in codes


# --- La règle seule -------------------------------------------------------------------------------


def gross_invoice(lines: list[LineItem], rate: Decimal, **changes: Any) -> Invoice:
    total = sum((x.amount or D(0) for x in lines), D(0))
    subtotal = (total / (1 + rate / 100)).quantize(CENT)
    values = {"tax_rate": rate, "subtotal": subtotal, "total": total, "line_items": lines}
    return Invoice.model_validate(values | {"tax_amount": total - subtotal} | changes)


@pytest.mark.parametrize("rate", [D(20), D(10), D("5.5"), D(19)])
def test_unit_price_rounded_from_the_reference_price(rate: Decimal) -> None:
    """Le commerçant fixe le prix TTC, le PU HT en est l'arrondi : toujours accepté."""
    rng = random.Random(f"référence {rate}")
    for _ in range(400):
        gross, quantity = D(rng.randint(50, 90000)) / 100, rng.randint(1, 60)
        price = (gross / (1 + rate / 100)).quantize(CENT, ROUND_HALF_UP)
        line = LineItem(quantity=D(quantity), unit_price=price, amount=quantity * gross)
        assert line_gap(gross_invoice([line], rate), line) is None, line


@pytest.mark.parametrize("share", [D(10), D(15), D(20), D(33)])
def test_unit_price_rounded_after_its_discount(share: Decimal) -> None:
    rng = random.Random(f"remise {share}")
    for _ in range(400):
        price, quantity = D(rng.randint(50, 90000)) / 100, rng.randint(1, 60)
        net = (price * (100 - share) / 100).quantize(CENT, ROUND_HALF_UP)
        discount = (quantity * price * share / 100).quantize(CENT, ROUND_HALF_UP)
        line = LineItem(
            quantity=D(quantity), unit_price=price, discount=discount, amount=quantity * net
        )
        invoice = Invoice(line_items=[line], subtotal=line.amount, total=line.amount)
        assert line_gap(invoice, line) is None, line


@pytest.mark.parametrize("rate", [D(0), D(20), D(10)])
def test_a_wrong_price_or_quantity_never_fits(rate: Decimal) -> None:
    """Prix faux d'au moins trois centimes, ou quantité fausse : la règle refuse toujours, sauf la
    quantité fausse qui tombe juste en HT (12 lu pour 10 à 20 %), que rien ne distingue."""
    rng = random.Random(f"faux {rate}")
    for _ in range(1500):
        price, quantity = D(rng.randint(20, 9000)) / 100, rng.choice([1, 2, 3, 10, 48, 500, 1000])
        amount = (quantity * price * (1 + rate / 100)).quantize(CENT, ROUND_HALF_UP)
        if rng.random() < 0.5:
            wrong = {"unit_price": price + rng.choice([-1, 1]) * D(rng.randint(3, 15)) / 100}
        else:
            read = D(quantity + rng.choice([1, 2, 5]))
            if read == quantity * (1 + rate / 100):
                continue
            wrong = {"quantity": read}
        line = LineItem(quantity=D(quantity), unit_price=price, amount=amount)
        assert line_gap(gross_invoice([line], rate), line) is None, line
        bad = line.model_copy(update=wrong)
        assert line_gap(gross_invoice([bad], rate), bad) is not None, (line, bad)


def test_an_absurd_price_is_a_gap_not_a_crash() -> None:
    line = LineItem(quantity=D(2), unit_price=D("9" * 28), amount=D(10))
    assert line_gap(gross_invoice([line], D(20)), line) is not None


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("listed", [True, False])
def test_disbursements_listed_or_added_after_the_lines(sign: int, listed: bool) -> None:
    """Débours (taxe de séjour) parmi les lignes, ou ajoutés en pied ; facture ou avoir négatif."""
    room = LineItem(quantity=D(2 * sign), unit_price=D(100), amount=D(220 * sign))
    tax = LineItem(description="Taxe de séjour", amount=D("3.30") * sign)
    invoice = Invoice(
        line_items=[room, tax] if listed else [room],
        subtotal=D(200 * sign),
        tax_rate=D(10),
        tax_amount=D(20 * sign),
        disbursements=D("3.30"),
        total=D("223.30") * sign,
    )
    assert line_gap(invoice, room) is None


def test_without_discount_the_unit_price_is_exact() -> None:
    line = LineItem(quantity=D(1000), unit_price=D("0.354"), amount=D(350))
    invoice = Invoice(line_items=[line], subtotal=D(350), tax_rate=D(20), total=D(420))
    assert line_gap(invoice, line) == D(354)
