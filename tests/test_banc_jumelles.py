"""Lignes de même désignation, sur des rangées construites, en secondes et sans modèle.

La rangée d'une telle ligne n'est choisie qu'à son montant. Sept relectures ont trouvé des couples
faux qui tombent juste (tarif avant la quantité, TVA de la ligne, conditionnement) : la réparation se
tait au moindre doute. Le banc tire mises en page, devises, unités et erreurs de lecture au hasard ;
une ligne réécrite doit être la ligne imprimée. La table dit ce qui doit rester réparé.
"""

from __future__ import annotations

import random
from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import MAX_TWINS, unit_price_from_row
from invoice_ai.domain.models import RawInvoice, RawLineItem
from invoice_ai.domain.normalize import parse_amount
from tests.test_prix_rangee_b2 import HEADER, document, item, raw

CENT = Decimal("0.01")
NAMES = ("Conseil", "Écran 27 pouces", "Eau minérale carton de 6", "Câbles réseau RJ45 3 m",
         "USB cable 3 m", "Pack of 10 pens", "Nuitée hôtel Lyon")  # fmt: skip
ALONE = {"p avancement a", "avancement p a"}
"""Mises en page sans quantité : le prix est tout le marché, la ligne juste reste sans quantité."""
LAYOUTS = (*["q p a"] * 4, *["q p % a"] * 4, "p q a", "q p ht tva ttc", "q p tva ttc", "q p % tva ttc",
           "q p tva p-ttc ttc", "q ht ttc a", "q p remise a", *ALONE)  # fmt: skip
MARKS = (("", " €"), ("", "€"), ("", ""), ("", " EUR"), ("", " CAD"), ("$", ""), ("$ ", ""),
         ("€ ", ""))  # fmt: skip
UNITS = ("", "", "", " h", " j", " kg", " m²", " pcs", " tonne", " KWH", " PCE", " HRS")
CONFUSED = str.maketrans("3856719", "8365174")


def invoice(lines: list[RawLineItem]) -> RawInvoice:
    return raw(lines, "1,00").model_copy(update={"tax_rate": "20 %"})


def number(value: Decimal, *, whole: bool = False) -> str:
    if whole and value == value.to_integral_value():
        return str(int(value))
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def sheet(rng: random.Random) -> tuple[list[str], list[RawLineItem], list[tuple[str, str]]]:
    """Rangées, lecture parfaite, et (quantité, prix) tels qu'imprimés."""
    name, layout = rng.choice(NAMES), rng.choice(LAYOUTS)
    (before, after), unit = rng.choice(MARKS), rng.choice(UNITS)
    only_total = rng.random() < 0.2  # « 45 120.00 $5,400.00 »
    percent = rng.choice(["20 %", "20%"])
    whole, decimals = rng.random() < 0.4, rng.random() < 0.4
    rows, lines, couples = [], [], []
    for _ in range(rng.randint(2, 3)):
        quantity = Decimal(rng.choice([1, 2, 3, 4, 6, 10, 12]))
        if decimals:
            quantity = Decimal(
                rng.choice(["0.75", "1.50", "2.50", "7.50", "3.25", "2.00", "120", "150.50"])
            )
        price = Decimal(rng.choice([5, 8, 15, 30, 45, 60, 80, 120, 250]))
        if rng.random() < 0.5:
            price = Decimal(rng.randint(50, 99999)) / 100
        share = Decimal(rng.choice([5, 20, 25, 40, 50, 60, 75, 100]))
        if layout in ALONE:
            quantity, price = Decimal(1), Decimal(rng.choice([1250, 2500, 3600, 3750, 4200, 12800]))
        net = (quantity * price).quantize(CENT)
        if layout in ALONE:
            net = (price * share / 100).quantize(CENT)
        tax = (net * Decimal("0.2")).quantize(CENT)
        both = (price * Decimal("1.2")).quantize(CENT)
        shown = {
            key: number(value, whole=whole)
            if only_total and key.startswith("p")
            else before + number(value, whole=whole) + after
            for key, value in {
                "p": price,
                "a": net,
                "ht": net,
                "tva": tax,
                "ttc": net + tax,
                "p-ttc": both,
            }.items()
        }
        count = number(quantity, whole=not decimals)
        shown |= {"q": count + unit, "%": percent, "remise": "10 %", "avancement": f"{share} %"}
        rows.append(" ".join([name, *(shown[key] for key in layout.split())]))
        gross = "ttc" in layout and rng.random() < 0.7
        line = item(name, count, shown["p"], shown["ttc" if gross else "a"])
        lines.append(line if layout not in ALONE else line.model_copy(update={"quantity": None}))
        couples.append((count, number(price, whole=whole)))
    return rows, lines, couples


def misread(rng: random.Random, lines: list[RawLineItem], k: int) -> RawLineItem:
    line, other = lines[k], rng.choice(lines)
    quantity, price = line.quantity or "", line.unit_price or ""
    changes: dict[str, str | None] = rng.choice([
        {"unit_price": other.unit_price}, {"quantity": other.quantity}, {"unit_price": quantity},
        {"quantity": price}, {"unit_price": price.translate(CONFUSED)}, {"unit_price": line.amount},
        {"quantity": quantity.translate(CONFUSED)}, {"quantity": None}, {"unit_price": None},
        {"quantity": "1", "unit_price": f"{quantity} {price}"},
        {"quantity": None, "unit_price": f"{quantity} {price}"},
        {"quantity": price, "unit_price": quantity}, {"amount": other.amount},
    ])  # fmt: skip
    return line.model_copy(update=changes)


def value(text: str | None) -> Decimal | None:
    return parse_amount(text, "fr").value if text else None


@pytest.mark.parametrize("seed", range(8))
def test_a_rewritten_line_is_the_printed_line(seed: int) -> None:
    rng = random.Random(seed)
    repaired = 0
    for _ in range(600):
        rows, lines, couples = sheet(rng)
        page = document(HEADER + "\n".join(rows) + "\n")
        assert unit_price_from_row(invoice(lines), page)[1] == [], rows
        k = rng.randrange(len(lines))
        read = [misread(rng, lines, k) if j == k else line for j, line in enumerate(lines)]
        fixed, _ = unit_price_from_row(invoice(read), page)
        for before, after, amount, couple in zip(
            read, fixed.line_items, (line.amount for line in lines), couples, strict=True
        ):
            if after != before:
                repaired += 1
                got = (value(after.quantity), value(after.unit_price), after.amount)
                assert got == (*map(value, couple), amount), (rows, before)
    assert repaired >= 20, repaired


ROWS = "Conseil {}\nConseil 2 80,00 160,00\n"


@pytest.mark.parametrize(
    ("printed", "quantity", "price", "amount", "kept"),
    [
        # Réparé : une valeur lue, ou les deux collées, confirme la rangée.
        ("3 625,97 € 1 877,91 €", "1", "3 625,97 €", "1 877,91 €", ("3", "625,97")),
        ("3 625,97 € 1 877,91 €", None, "3 625,97 €", "1 877,91 €", ("3", "625,97")),
        ("3 625,97 EUR 20% 1 877,91 EUR", "1", "3 625,97", "1 877,91", ("3", "625,97")),
        ("3 625,97 € 20 % 1 877,91 €", "3", "80,00", "1 877,91 €", ("3", "625,97")),
        ("3 h 625,97 1 877,91", "8", "625,97", "1 877,91", ("3", "625,97")),
        # Silence : ordre inconnu, colonne de plus, devise à la place d'une quantité.
        ("60 7,50 450,00", "1", "60 7,50", "450,00", None),
        ("60 7,50 € 450,00 €", "1", "60 7,50 €", "450,00 €", None),
        ("7,50 60 450,00", "1", "7,50 60", "450,00", None),
        ("60 7,50 450,00", "8", "68", "450,00", None),
        ("7,50 60 450,00", "8", "7,50", "450,00", None),
        ("6 25,00 20% 30,00 180,00", "6", "25,00", "180,00", None),
        ("6 25,00 20% 30,00 180,00", "6", "28,00", "180,00", None),
        ("12 150,00 m² 1 800,00 €", "1", "12 150,00", "1 800,00 €", None),
        ("12 150,00 m² 1 800,00 €", "150,00", "12 150,00", "1 800,00 €", None),
        ("45 120,00 $5 400,00", "1", "45 120,00", "$5 400,00", None),
        ("45 120,00 € 5 400,00", "1", "45 120,00", "€ 5 400,00", None),
        ("12 150,00 KWH 1 800,00", "1", "12 150,00", "1 800,00", None),
        ("12 150,00 PCE 1 800,00 €", "1", "12 150,00", "1 800,00 €", None),
        ("3 600,00 € 50 % 1 800,00 €", None, "3 600,00 €", "1 800,00 €", None),
        ("3 600,00 € 50 % 1 800,00 €", "1", "3 600,00 €", "1 800,00 €", None),
        ("1 250,00 € 20 % 250,00 €", None, "1 250,00 €", "250,00 €", None),
        ("1 250,00 € 20 % 250,00 €", None, "250,00 €", "250,00 €", None),
        ("12 800,00 € 25 % 9 600,00 €", None, "12 800,00 €", "9 600,00 €", None),
        ("45 120,00 5 400,00", "1", "45 120,00", "5 400,00", None),
        ("6 30,00 € 150,00 € 180,00 €", "6", "25,00 €", "180,00 €", None),
        ("45 0,75 h 33,75", "0,75 h", "0,75", "33,75", None),
        ("30 € 3,25 97,50 €", "30", "8,00", "97,50 €", None),
        ("30 CAD 3,25 97,50 CAD", "30", "8,00", "97,50 CAD", None),
        ("6 25,00 € 30,00 € 180,00 €", "6", "25,00 €", "180,00 €", None),
        ("6 25,00 € 150,00 € 30,00 € 180,00 €", "6", "25,00 €", "180,00 €", None),
    ],
)
def test_twin_lines_are_repaired_or_left_alone(
    printed: str, quantity: str | None, price: str, amount: str, kept: tuple[str, str] | None
) -> None:
    first = item("Conseil", "", price, amount).model_copy(update={"quantity": quantity})
    lines = [first, item("Conseil", "2", "80,00", "160,00")]
    fixed, _ = unit_price_from_row(invoice(lines), document(HEADER + ROWS.format(printed)))
    got = fixed.line_items[0]
    assert (got.quantity, got.unit_price) == (kept or (quantity, price))
    assert fixed.line_items[1] == lines[1]


def test_a_longer_name_keeps_its_row() -> None:
    """« Conseil » lu deux fois, dont une pour « Conseil senior », qui est aussi une autre ligne."""
    page = document(HEADER + "Conseil 3 625,97 € 1 877,91 €\nConseil senior 4 100,00 € 400,00 €\n")
    lines = [item("Conseil", "1", "3 625,97 €", "1 877,91 €"),
             item("Conseil", "1", "100,00", "400,00"),
             item("Conseil senior", "4", "100,00", "400,00")]  # fmt: skip
    assert unit_price_from_row(invoice(lines), page)[1] == []


def test_two_rows_with_the_same_amount_are_left_alone() -> None:
    page = document(
        HEADER + "Conseil 2 50,00 100,00\nConseil 4 25,00 100,00\nConseil 1 30,00 30,00\n"
    )
    lines = [item("Conseil", "2", "25,00", "100,00"), item("Conseil", "1", "30,00", "30,00")]
    assert unit_price_from_row(invoice(lines), page)[1] == []


def test_a_long_run_of_twin_lines_is_left_alone() -> None:
    """Chaque jumelle est cherchée dans toutes les rangées : le temps doit rester borné."""
    for count, repaired in ((MAX_TWINS, 1), (MAX_TWINS + 1, 0)):
        rows = [f"Conseil 2 {k},50 € {2 * k + 1},00 €" for k in range(10, 10 + count)]
        lines = [item("Conseil", "2", f"{k},50", f"{2 * k + 1},00") for k in range(10, 10 + count)]
        lines[3] = lines[3].model_copy(update={"unit_price": "99,99"})
        fixed = unit_price_from_row(invoice(lines), document(HEADER + "\n".join(rows)))
        assert len(fixed[1]) == repaired


def test_the_rows_of_twin_lines_follow_their_order() -> None:
    page = document(HEADER + "Conseil 3 625,97 1 877,91\nConseil 4 388,54 1 554,16\n")
    lines = [item("Conseil", "4", "625,97", "1 554,16"), item("Conseil", "3", "388,54", "1 877,91")]
    assert unit_price_from_row(invoice(lines), page)[1] == []
