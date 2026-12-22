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
    "désignation lue sans « carton de 6 »": (
        BORDEAUX.format(5, "125,00 €", 2, "130,50 €"),
        [
            ("Bordeaux rouge 2019", "5", "130,50", None, "750,00"),
            ("Bordeaux rouge 2020", "2", "130,50", None, "313,20"),
        ],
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
    "quantité 6 pour 5, la TVA de 20 % compense": (
        """Nuitée hôtel 5 83,33 € 20 % 100,00 € 500,00 €
Location salle 1 250,00 € 20 % 300,00 € 300,00 €
Total HT 666,67 €
TVA 20 % 133,33 €
Total TTC 800,00 €
""",
        [
            ("Nuitée hôtel", "6", "83,33", None, "500,00"),
            ("Location salle", "1", "250,00", None, "300,00"),
        ],
        taxed("666,67", "20 %", "133,33", "800,00"),
        0,
        ("5", "1E+2"),
    ),
    "quantité 600 pour 500, la TVA de 20 % compense": (
        """Gobelet carton 500 0,57 € 20 % 342,00 €
Touillette bois 100 0,10 € 20 % 12,00 €
Total HT 295,00 €
TVA 20 % 59,00 €
Total TTC 354,00 €
""",
        [
            ("Gobelet carton", "600", "0,57", None, "342,00"),
            ("Touillette bois", "100", "0,10", None, "12,00"),
        ],
        taxed("295,00", "20 %", "59,00", "354,00"),
        0,
        ("5E+2", "0.57"),
    ),
    "désignation sur deux rangées, 5 lu pour 6": (
        """Perceuse sans 6 15,00 € 20 % 90,00 €
fil
Formation outillage 6 10,00 € 10 % 60,00 €
Total HT 129,55 €
Total TVA 20,45 €
Total TTC 150,00 €
""",
        [
            ("Perceuse sans fil", "5", "15,00", None, "90,00"),
            ("Formation outillage", "6", "10,00", None, "60,00"),
        ],
        {"subtotal": "129,55", "tax_amount": "20,45", "total": "150,00"},
        0,
        ("6", "15"),
    ),
    "quantité 1, montant TTC lu comme prix": (
        """Café en grains 1 122,97 € 20 % 147,56 €
Perceuse sans fil 3 20,00 € 20 % 72,00 €
Total HT 182,97 €
TVA 20 % 36,59 €
Total TTC 219,56 €
""",
        [
            ("Café en grains", "1", "147,56", None, "147,56"),
            ("Perceuse sans fil", "3", "20,00", None, "72,00"),
        ],
        taxed("182,97", "20 %", "36,59", "219,56"),
        0,
        ("1", "122.97"),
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


@pytest.mark.parametrize(
    ("row", "rate", "wrong"),
    [
        ("40 1,00 € 5 % 5,5 % 38,00 €", "5,5 %", "5,5 %"),
        ("1000 0,08 € 25 % 20 % 60,00 €", "20 %", "20 %"),
        ("1000 0,05 € 20 % 10 % 40,00 €", "10 %", "10 %"),
        ("500 0,20 € 5,00 € 5,5 % 95,00 €", "5,5 %", "5,5 %"),
    ],
)
def test_the_vat_rate_read_as_a_discount_never_passes(row: str, rate: str, wrong: str) -> None:
    """La colonne Taux recopiée en remise : l'écart ne doit pas passer pour un arrondi."""
    quantity, price, *_ = row.split()
    amount = D(row.split()[-2].replace(",", "."))
    share = D(rate.split()[0].replace(",", "."))
    tax = ((amount + 100) * share / 100).quantize(CENT, ROUND_HALF_UP)
    fr = {k: f"{v:.2f}".replace(".", ",")
          for k, v in (("ht", amount + 100), ("tva", tax), ("ttc", amount + 100 + tax))}  # fmt: skip
    rows = f"""Vis à bois {row}
Caisse à outils 1 100,00 € {rate} 100,00 €
Total HT {fr["ht"]} €
TVA {rate} {fr["tva"]} €
Total TTC {fr["ttc"]} €
"""
    lines: list[Line] = [
        ("Vis à bois", quantity, price, wrong, row.split()[-2]),
        ("Caisse à outils", "1", "100,00", None, "100,00"),
    ]
    status, codes, kept = outcome(rows, lines, taxed(fr["ht"], rate, fr["tva"], fr["ttc"]))
    assert status == "needs_review", (kept, codes)


# --- Une facture juste, bien lue, est approuvée telle quelle ------------------------------------

DEUX_TAUX = """Perceuse sans fil 2 50,00 € 20 % 120,00 €
Café en grains 10 10,00 € 5,5 % 105,50 €
"""
DEUX_TAUX_LUS: list[Line] = [
    ("Perceuse sans fil", "2", "50,00", None, "120,00"),
    ("Café en grains", "10", "10,00", None, "105,50"),
]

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
    "deux taux, aucun au pied": (
        DEUX_TAUX + "Total HT 200,00 €\nTotal TVA 25,50 €\nTotal TTC 225,50 €\n",
        DEUX_TAUX_LUS,
        {"subtotal": "200,00", "tax_amount": "25,50", "total": "225,50"},
    ),
    "petit total, taux non lu": (
        """Clé plate 3 1,39 € 20 % 5,00 €
Total HT 4,17 €
TVA 0,83 €
Total TTC 5,00 €
""",
        [("Clé plate", "3", "1,39", None, "5,00")],
        {"subtotal": "4,17", "tax_amount": "0,83", "total": "5,00"},
    ),
    "quantité et prix imprimés sous la ligne": (
        """Menu du jour 50,00 €
2 x 25,00 €
Boisson 12,00 €
3 x 4,00 €
Total HT 62,00 €
TVA non applicable, art. 293 B du CGI
Total à payer 62,00 €
""",
        [
            ("Menu du jour", "2", "25,00", None, "50,00"),
            ("Boisson", "3", "4,00", None, "12,00"),
        ],
        exempt("62,00"),
    ),
    "référence chiffrée, quantité 1 sous-entendue": (
        """4521 Audit de sécurité 1 500,00 €
4522 Déplacement 80,00 €
Total HT 1 580,00 €
TVA non applicable, art. 293 B du CGI
Total à payer 1 580,00 €
""",
        [
            ("Audit de sécurité", None, "1 500,00", None, "1 500,00"),
            ("Déplacement", None, "80,00", None, "80,00"),
        ],
        exempt("1 580,00"),
    ),
    "quantité 1 sous-entendue": (
        """Audit de sécurité 2026 1 500,00 €
Déplacement 80,00 €
Total HT 1 580,00 €
TVA non applicable, art. 293 B du CGI
Total à payer 1 580,00 €
""",
        [
            ("Audit de sécurité 2026", "1", "1 500,00", None, "1 500,00"),
            ("Déplacement", "1", "80,00", None, "80,00"),
        ],
        exempt("1 580,00"),
    ),
}


@pytest.mark.parametrize("name", JUSTES)
def test_a_right_reading_is_approved_as_it_is(name: str) -> None:
    rows, lines, totals = JUSTES[name]
    status, codes, kept = outcome(rows, lines, totals)
    assert (status, codes) == ("approved", [])
    for line, row in zip(lines, kept, strict=True):
        read = [D(x.replace(" ", "").replace(",", ".")) for x in line[1:3] if x]
        assert [D(x) for x in row[1:3] if x] == read, row


def test_foreign_vat_not_read_takes_the_gross_unit_price() -> None:
    """« PU HT, PU TTC, Total TTC » à 21 %, taux non lu : quantité × PU TTC = montant."""
    rows = """Café en grains 12 397,30 € 21 % 480,73 € 5 768,76 €
Formation utilisateurs 4 5,00 € 21 % 6,05 € 24,20 €
Total HT 4 787,57 €
TVA 21 % 1 005,39 €
Total TTC 5 792,96 €
"""
    lines: list[Line] = [
        ("Café en grains", "13", "397,30", None, "5 768,76"),
        ("Formation utilisateurs", "4", "5,00", None, "24,20"),
    ]
    totals = {"subtotal": "4 787,57", "tax_amount": "1 005,39", "total": "5 792,96"}
    status, codes, kept = outcome(rows, lines, totals)
    assert status == "approved", codes
    assert [row[1:3] for row in kept] == [("12", "480.73"), ("4", "5")]


def test_foreign_vat_not_read_is_deduced_from_the_totals() -> None:
    """La même, désignations coupées : aucune rangée sûre, la règle seule doit suffire."""
    rows = """Formation 1 5,00 € 21 % 6,05 € 6,05 €
utilisateurs
Nuitée hôtel 12 163,91 € 21 % 198,33 € 2 379,96 €
Lyon
Total HT 1 971,91 €
TVA 21 % 414,10 €
Total TTC 2 386,01 €
"""
    lines: list[Line] = [
        ("Formation utilisateurs", "1", "5,00", None, "6,05"),
        ("Nuitée hôtel Lyon", "12", "163,91", None, "2 379,96"),
    ]
    totals = {"subtotal": "1 971,91", "tax_amount": "414,10", "total": "2 386,01"}
    status, codes, _ = outcome(rows, lines, totals)
    assert status == "approved", codes


@pytest.mark.parametrize("currency", [" €", ""])
def test_the_quantity_equal_to_the_net_price_is_still_a_quantity(currency: str) -> None:
    rows = f"""Nuitée hôtel Lyon 8 8,00{currency} 19 % 9,52{currency} 76,16{currency}
Vis à bois 250 0,15 € 19 % 0,18 € 45,00 €
Total HT 101,82 €
TVA 19 % 19,34 €
Total TTC 121,16 €
"""
    lines: list[Line] = [
        ("Nuitée hôtel Lyon", "8", "9,00", None, "76,16"),
        ("Vis à bois", "250", "0,15", None, "45,00"),
    ]
    totals = {"subtotal": "101,82", "tax_amount": "19,34", "total": "121,16"}
    status, codes, kept = outcome(rows, lines, totals)
    assert status == "approved", codes
    assert [row[1:3] for row in kept] == [("8", "9.52"), ("2.5E+2", "0.15")]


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
    # Sous 3 €, l'arrondi du prix ne se distingue plus d'une autre remise : la ligne est relue.
    for _ in range(400):
        price, quantity = D(rng.randint(300, 90000)) / 100, rng.randint(1, 60)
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


@pytest.mark.parametrize(
    ("row", "quantity", "price"),
    [
        ("3 h 100,00 € 300,00 €", "3 h", "100,00 €"),
        ("2,5 h 120,00 € 300,00 €", "2,5 h", "120,00 €"),
        ("3 100,00 €/jour 300,00 €", "3", "100,00 €/jour"),
        ("3 m² 100,00 € 20 % 300,00 €", "3 m²", "100,00 €"),
        ("1h30 200,00 € 60,00 € 300,00 €", "1,5", "200,00 €"),
        ("300,00 € 20 % 60,00 € 300,00 €", None, "300,00 €"),
        ("20 % 60,00 € 300,00 €", None, "300,00 €"),
        ("20 % 60,00 € 300,00 €", "1", "300,00 €"),
        ("3 20 % 60,00 € 300,00 €", "3", None),
        ("novembre 2026 300,00 €", "1", "300,00 €"),
        ("1 300,00 €", None, "300,00 €"),
        ("Forfait 300,00 € 20,00 300,00 €", "Forfait", "300,00 €"),
        ("3 100,00 € 300,00 €", None, None),  # incomplète, jamais fausse
    ],
)
def test_a_value_nothing_on_the_row_contradicts_is_not_a_doubt(
    row: str, quantity: str | None, price: str | None
) -> None:
    """Unité recopiée, quantité ou prix que la rangée n'imprime pas : aucun autre nombre de la
    rangée n'explique le montant, la lecture reste approuvée."""
    page = f"Audit de sécurité {row}\nTotal HT 300,00 €\nTVA 20 % 60,00 €\nTotal TTC 360,00 €\n"
    lines: list[Line] = [("Audit de sécurité", quantity, price, None, "300,00 €")]
    totals = taxed("300,00 €", "20 %", "60,00 €", "360,00 €")
    assert outcome(page, lines, totals)[:2] == ("approved", [])


@pytest.mark.parametrize(
    ("quantity", "price"),
    [("6", "14,40"), ("5", "2,00"), ("9", "2,00"), ("5", "14,40"), ("1", "14,40"), ("6", "2,00")],
)
def test_the_vat_of_a_line_is_never_taken_for_its_price(quantity: str, price: str) -> None:
    """6 fois la TVA d'une ligne à 20 % vaut toujours son TTC, quel que soit son prix : la
    réparation ne la choisit pas. Lue d'emblée (6 × 2,40), elle passe : rien ne la distingue d'un
    prix TTC."""
    rows = """Adaptateur 10 2,00 20,00 20% 4,00 24,00
Câble réseau 6 2,00 20% 2,40 14,40
Total HT 32,00
TVA 20 % 6,40
Total TTC 38,40
"""
    lines: list[Line] = [
        ("Adaptateur", "10", "2,00", None, "24,00"),
        ("Câble réseau", quantity, price, None, "14,40"),
    ]
    status, _, kept = outcome(rows, lines, taxed("32,00", "20 %", "6,40", "38,40"))
    assert status == "needs_review" or kept[1][1:3] == ("6", "2")


@pytest.mark.parametrize("discount", ["50 %", "50%"])
def test_the_number_of_a_percentage_is_no_quantity(discount: str) -> None:
    """« 50 % » lu quantité 50 : 50 × 0,08 tombe juste, mais la rangée imprime 100 × 0,04."""
    rows = f"Sachet de thé 100 0,08 € {discount} 0,04 € 4,00 €\nTotal HT 4,00 €\n"
    lines: list[Line] = [("Sachet de thé", "50", "0,08", None, "4,00")]
    assert outcome(rows, lines, exempt("4,00"))[:2] == ("needs_review", ["line_value_not_on_row"])


@pytest.mark.parametrize(
    ("description", "quantity"),
    [("Bordeaux rouge", "7"), ("Bordeaux rouge carton de 12", "12")],
)
def test_a_number_of_the_description_is_never_the_quantity(description: str, quantity: str) -> None:
    """12 × 125 et 10 × 125 + 20 % valent 1 500 : le « 12 » de la désignation, même lue à moitié,
    n'est ni repris par la réparation, ni laissé passer comme quantité."""
    rows = """10 Bordeaux rouge carton de 12 125,00 € 1 500,00 €
Total HT 1 250,00 €
TVA 20 % 250,00 €
Total TTC 1 500,00 €
"""
    lines: list[Line] = [(description, quantity, "125,00", None, "1 500,00")]
    status, _, kept = outcome(rows, lines, taxed("1 250,00", "20 %", "250,00", "1 500,00"))
    assert status == "needs_review" or kept[0][1] == "1E+1", kept


@pytest.mark.parametrize(
    ("printed", "quantity", "price"),
    [
        ("60 € 7,50 450 €", "7,50", "60 €"),
        ("50 € 2,00 100,00 €", "2,00", "50 €"),
        ("50 € 2,00 100 €", "2", "50 €"),
        ("40 €/h 2,50 100 €", "2,50", "40 €/h"),
        ("40 2,50 100", "2,50", "40"),
        ("2,50 40 € 100 €", "2,50", "40 €"),
        ("2,50 h 40 € 100 €", "2,50 h", "40 €"),
    ],
)
def test_a_round_price_and_a_quantity_with_two_decimals_are_right(
    printed: str, quantity: str, price: str
) -> None:
    """« Tarif | Heures | Total » d'un prestataire : ni le format ni l'ordre ne dit qui est qui."""
    amount = printed.split()[-2] if printed.endswith("€") else printed.split()[-1]
    rows = f"Intégration maquette {printed}\nTotal HT {amount} €\n"
    lines: list[Line] = [("Intégration maquette", quantity, price, None, amount)]
    assert outcome(rows, lines, exempt(amount))[:2] == ("approved", [])


@pytest.mark.parametrize("price", ["40 €", "40€", "$40"])
def test_a_round_price_with_its_currency_is_never_the_repaired_quantity(price: str) -> None:
    """Quantité et prix tous deux mal lus : la devise dit que 40 est le prix."""
    rows = f"Conseil 2,50 {price} 100,00\nTotal HT 100,00 €\n"
    lines: list[Line] = [("Conseil", "3", "48", None, "100,00")]
    status, _, kept = outcome(rows, lines, exempt("100,00"))
    assert status == "needs_review" and kept[0][1:3] == ("3", "48"), kept


@pytest.mark.parametrize(
    ("printed", "read"),
    [
        ("250 4,00 h", ("4,00 h", None)),
        ("250 4,00 h", ("1", "4,00 h 250")),
        ("250 4,00", ("4,00 h", "210")),
        ("250 4,00", (None, "250 €/h")),
    ],
)
def test_a_quantity_read_or_printed_with_its_unit_is_never_the_price(
    printed: str, read: tuple[str | None, str | None]
) -> None:
    rows = f"Nuitée hôtel Lyon {printed} 1 000\nTotal HT 1 000\n"
    lines: list[Line] = [("Nuitée hôtel Lyon", *read, None, "1 000")]
    kept = outcome(rows, lines, exempt("1 000"))[2]
    assert kept[0][1:3] != ("2.5E+2", "4"), kept


JUMELLES = """{header}Conseil {first}
Conseil {second}
Total HT {ht} €
"""


@pytest.mark.parametrize("mark", ["", " €", " EUR"])
@pytest.mark.parametrize("unit", ["", " h", " m²"])
@pytest.mark.parametrize("read", [("7", "60"), (None, "60"), ("1", "68"), ("1", "1,00 60")])
def test_a_quantity_one_never_becomes_the_price(
    read: tuple[str | None, str], unit: str, mark: str
) -> None:
    """« 1,00 60 60 » : le prix 60 est imprimé deux fois, il reste un prix."""
    rows = JUMELLES.format(header="", first=f"1,00{unit} 60{mark} 60{mark}",
                           second=f"2,00{unit} 80{mark} 160{mark}", ht="220")  # fmt: skip
    lines: list[Line] = [("Conseil", *read, None, "60"), ("Conseil", "2,00", "80", None, "160")]
    status, _, kept = outcome(rows, lines, exempt("220"))
    assert kept[0][1:3] != ("6E+1", "1"), (status, kept)


@pytest.mark.parametrize("read", [("1", "7,50 60"), ("8", "68"), ("7", "66"), ("1", "60")])
def test_a_quantity_with_two_decimals_glued_to_a_round_price_goes_to_review(
    read: tuple[str, str],
) -> None:
    rows = JUMELLES.format(header="", first="7,50 60 450,00", second="2,00 80 160,00", ht="610,00")
    lines: list[Line] = [
        ("Conseil", *read, None, "450,00"),
        ("Conseil", "2,00", "80", None, "160,00"),
    ]
    assert outcome(rows, lines, exempt("610,00"))[0] == "needs_review"


@pytest.mark.parametrize(
    ("header", "first", "repaired"),
    [
        ("Désignation PU HT Qté Total" + "\n", "12,50 4 50,00", True),
        ("Désignation Qté PU HT Total" + "\n", "12,50 4 50,00", False),
        ("Désignation Qté PU HT Total" + "\n", "4 12,50 50,00", True),
        ("Désignation Tarif Heures Total" + "\n", "4 12,50 50,00", False),
        ("", "4 12,50 50,00", True),
        ("", "12,50 4 50,00", False),
        ("", "12,50 € 4 50,00", True),
    ],
)
def test_the_header_tells_the_order_of_quantity_and_price(
    header: str, first: str, repaired: bool
) -> None:
    rows = JUMELLES.format(header=header, first=first, second="2 80,00 160,00", ht="210,00")
    lines: list[Line] = [
        ("Conseil", "4", "80,00", None, "50,00"),
        ("Conseil", "2", "80,00", None, "160,00"),
    ]
    status, _, kept = outcome(rows, lines, exempt("210,00"))
    assert (status == "approved") is repaired, kept
    assert kept[0][1:3] == (("4", "12.5") if repaired else ("4", "8E+1")), kept


@pytest.mark.parametrize(
    ("printed", "quantity", "amount"),
    [
        ("3 1 500,00 € 300,00 €", "3", "1 800,00 €"),
        ("3 9 000,00 € 1 800,00 €", "3", "10 800,00 €"),
        ("1 500,00 € 100,00 €", "1", "600,00 €"),
        ("1 20 % 500,00 €", "1", "600,00 €"),
    ],
)
def test_a_row_without_a_unit_price_is_left_alone(printed: str, quantity: str, amount: str) -> None:
    """Colonnes « Qté | HT | TVA | TTC », lues parfaitement : pas de prix, rien à signaler."""
    net = {"1 800,00 €": "1 500,00", "10 800,00 €": "9 000,00", "600,00 €": "500,00"}[amount]
    vat = {"1 800,00 €": "300,00", "10 800,00 €": "1 800,00", "600,00 €": "100,00"}[amount]
    rows = f"Location salle {printed} {amount}\nTotal HT {net} €\nTVA 20 % {vat} €\n"
    lines: list[Line] = [("Location salle", quantity, None, None, amount)]
    totals = taxed(net, "20 %", vat, amount.removesuffix(" €"))
    assert outcome(rows + f"Total TTC {amount}\n", lines, totals)[:2] == ("approved", [])


@pytest.mark.parametrize(
    ("printed", "read"),
    [
        ("3 h 60,00 € 180,00 €", ("60,00", "3 h")),
        ("12 m² 15,00 € 180,00 €", ("15,00", "12 m²")),
        ("3 nuits 60,00 € 180,00 €", ("60,00", "3 nuits")),
        ("4 h 45,00 € 180,00 €", ("45,00 €", "4 h")),
        ("45,00 4 u 180,00", ("45,00", "4 u")),
        ("3 h 60 180,00", ("60", "3 h")),
        ("4 days $ 45.00 $ 180.00", ("45.00", "4")),
    ],
)
def test_a_price_read_with_the_unit_of_the_quantity_goes_to_review(
    printed: str, read: tuple[str, str]
) -> None:
    amount = "180.00" if "$" in printed else "180,00"
    rows = f"Conseil {printed}\nTotal HT {amount}\n"
    lines: list[Line] = [("Conseil", *read, None, amount)]
    status, codes, _ = outcome(rows, lines, exempt(amount))
    assert status == "needs_review" and "line_value_not_on_row" in codes


@pytest.mark.parametrize("price", ["60 €", "60 EUR", "60 HT", "60 €/h", "60,00 net", "60"])
def test_a_price_with_its_own_mark_is_not_a_quantity(price: str) -> None:
    rows = f"Conseil {price} 3 180,00 €\nTotal HT 180,00 €\n"
    lines: list[Line] = [("Conseil", "3", price, None, "180,00 €")]
    assert outcome(rows, lines, exempt("180,00"))[:2] == ("approved", [])


@pytest.mark.parametrize(
    ("printed", "read", "right"),
    [
        ("150 USD 12.50 1,875 USD", ("150", "150"), False),  # tarif d'abord, 150 USD est un prix
        ("€ 12 1,25 € 15", ("1,25", "1,25"), False),
        ("$150 12.50 $1,875", ("150", "150"), False),
        ("3 $ 40.00 $ 120.00", ("3", "120.00"), True),
        ("3 40,00 € 120,00 € 20%", ("3", "120,00"), True),
    ],
)
def test_a_number_with_its_currency_is_a_price_on_either_side(
    printed: str, read: tuple[str, str], right: bool
) -> None:
    amount = next(a for a in ("1,875", "15", "120.00", "120,00") if f" {a}" in f"{printed} "
                  .replace("$1", "$ 1"))  # fmt: skip
    lines: list[Line] = [("Conseil", *read, None, amount)]
    status, codes, kept = outcome(f"Conseil {printed}\nTotal HT {amount}\n", lines, exempt(amount))
    if right:
        assert kept[0][1:3] == ("3", "4E+1") and "line_amount_mismatch" not in codes
    else:
        assert status == "needs_review" and "line_amount_mismatch" in codes, kept


def test_a_price_read_alone_in_the_place_of_the_quantity_goes_to_review() -> None:
    rows = "Abonnement 1 t 75,00 € 0,00 € 75,00 €\nTotal HT 75,00 €\n"
    lines: list[Line] = [("Abonnement", "75,00", None, None, "75,00 €")]
    assert outcome(rows, lines, exempt("75,00"))[0] == "needs_review"


@pytest.mark.parametrize("printed", ["12 h 12 € 144 €", "12 EUR 12 ml 144 EUR", "5 ea €5 €25"])
def test_a_quantity_equal_to_its_price_is_not_swapped(printed: str) -> None:
    amount = printed.rsplit(" ", 1)[1] if "ea" in printed else printed.split(" ", 4)[4]
    value = printed.split()[0]
    lines: list[Line] = [("Conseil", value, value, None, amount)]
    net = amount.strip("€ EUR")
    codes = outcome(f"Conseil {printed}\nTotal HT {net}\n", lines, exempt(net))[1]
    assert "line_value_not_on_row" not in codes


@pytest.mark.parametrize(("read", "right"), [(("30,00", "1,50"), False), (("1,50", "30,00"), True)])
def test_a_gross_line_read_the_wrong_way_round_goes_to_review(
    read: tuple[str, str], right: bool
) -> None:
    rows = "Support 1,50 30,00 € 45,00 € 9,00 € 54,00 €\nTotal HT 45,00 €\nTVA 20 % 9,00 €\n"
    lines: list[Line] = [("Support", *read, None, "54,00 €")]
    status = outcome(rows + "Total TTC 54,00 €\n", lines, taxed("45,00", "20 %", "9,00", "54,00"))[
        0
    ]
    assert (status == "approved") is right


@pytest.mark.parametrize(("price", "right"), [("721,88 €", False), ("121,88 €", True)])
def test_a_price_read_alone_is_printed_on_its_row(price: str, right: bool) -> None:
    rows = "Café en grains 1 kg 121,88 € 121,88 €\nTotal HT 121,88 €\n"
    lines: list[Line] = [("Café en grains 1 kg", None, price, None, "121,88 €")]
    assert (outcome(rows, lines, exempt("121,88"))[0] == "approved") is right


@pytest.mark.parametrize(
    ("header", "first", "price"),
    [
        ("", "4 12,50 50,00", "4 12,50"),
        ("Désignation PU HT Qté Total\n", "12,50 4 50,00", "12,50 4"),
    ],
)
def test_values_glued_in_the_printed_order_confirm_the_row(
    header: str, first: str, price: str
) -> None:
    rows = JUMELLES.format(header=header, first=first, second="2 80,00 160,00", ht="210,00")
    lines: list[Line] = [
        ("Conseil", "1", price, None, "50,00"),
        ("Conseil", "2", "80,00", None, "160,00"),
    ]
    status, _, kept = outcome(rows, lines, exempt("210,00"))
    assert (status, kept[0][1:3]) == ("approved", ("4", "12.5"))


def test_twin_lines_are_never_repaired_when_no_read_value_is_printed() -> None:
    """« 60 7,50 450,00 » (tarif d'abord, sans en-tête) lu 8 × 68 : rien ne dit que 60 est la
    quantité, et la rangée n'est choisie qu'au montant."""
    rows = JUMELLES.format(header="", first="60 7,50 450,00", second="80 2,00 160,00", ht="610,00")
    lines: list[Line] = [
        ("Conseil", "8", "68", None, "450,00"),
        ("Conseil", "2,00", "80", None, "160,00"),
    ]
    assert outcome(rows, lines, exempt("610,00"))[0] == "needs_review"


def test_a_commission_rate_times_a_base_is_right() -> None:
    rows = "Commission apport 1 500,00 € 0,10 150,00 €\nTotal HT 150,00 €\n"
    lines: list[Line] = [("Commission apport", "1 500,00 €", "0,10", None, "150,00 €")]
    assert outcome(rows, lines, exempt("150,00"))[:2] == ("approved", [])


@pytest.mark.parametrize("unit", ["", " h"])
@pytest.mark.parametrize("currency", ["", " €", "€"])
@pytest.mark.parametrize("read", [("2,50", "48"), ("2,50", None), (None, "40"), ("2", "40"),
                                  ("2,50", "4"), ("25", "40")])  # fmt: skip
def test_a_repair_never_swaps_quantity_and_price(
    unit: str, currency: str, read: tuple[str | None, str | None]
) -> None:
    """« 2,50 40 € 100 € » : 40 × 2,50 tombe juste aussi, et n'est jamais retenu."""
    rows = f"""Conseil 2,50{unit} 40{currency} 100{currency}
Conseil 1,50{unit} 60{currency} 90{currency}
Total HT 190 €
TVA 20 % 38 €
Total TTC 228 €
"""
    lines: list[Line] = [
        ("Conseil", *read, None, "100"),
        ("Conseil", "1,50", "60", None, "90"),
    ]
    kept = outcome(rows, lines, taxed("190", "20 %", "38", "228"))[2]
    assert kept[0][1:3] != ("4E+1", "2.5"), kept


def test_an_unreadable_row_goes_to_review_without_a_long_search() -> None:
    numbers = " ".join(f"{n},17" for n in range(100, 1300))
    rows = f"Audit de sécurité {numbers} 300,00 €\nTotal HT 300,00 €\n"
    lines: list[Line] = [("Audit de sécurité", "3", "100,00", None, "300,00")]
    assert outcome(rows, lines, exempt("300,00"))[0] == "needs_review"
