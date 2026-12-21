"""Réécriture des lignes sur des rangées construites, en secondes et sans modèle.

Relecture de la PR 69 : un nombre de la désignation était pris pour la quantité (à 20 %, le « 6 »
de « carton de 6 » × la TVA de la ligne vaut son TTC), et une désignation répétée par le modèle ne
bloquait plus rien. Deux propriétés, sur des désignations qui portent des nombres :
- une facture juste lue parfaitement n'est jamais réécrite ;
- une ligne réécrite est toujours une ligne imprimée, quelles que soient les erreurs de lecture.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Iterator
from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import unit_price_from_row
from invoice_ai.domain.models import RawInvoice, RawLineItem
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import line_gap
from tests.test_prix_rangee_b2 import document, item

FAMILIES = (
    ("Bordeaux rouge 2019 carton de 6", "Bordeaux rouge 2020 carton de 6", "Bordeaux rouge 2021"),
    ("Eau minérale lot de 4", "Eau minérale lot de 5", "Eau minérale lot de 6"),
    ("Café en grains 1 kg", "Café en grains 5 kg", "Café en grains 10 kg"),
    ("Pose menuiserie lot 5", "Pose menuiserie lot 6", "Pose menuiserie lot 11"),
    ("Vis bois 4 x 40", "Vis bois 5 x 50", "Vis bois 6 x 60"),
    ("Carte cadeau 30 €", "Carte cadeau 50 €", "Carte cadeau 100 €"),
)
CENT = Decimal("0.01")
Row = tuple[str, RawLineItem]


def money(value: Decimal) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " €"


def printed(layout: str, name: str, quantity: int, price: Decimal, rate: Decimal) -> Row:
    """Rangée imprimée et sa lecture parfaite."""
    if layout == "prix au cent":
        quantity *= 100
    net = (quantity * price / (100 if layout == "prix au cent" else 1)).quantize(CENT)
    tax = (net * rate / 100).quantize(CENT)
    columns = f"{money(net)} {money(tax)} {money(net + tax)}"
    if layout == "forfait":
        line = RawLineItem(description=name, amount=money(net))
        return f"{name} {columns}", line
    if layout in ("PU TTC", "PU TTC d'abord"):
        gross = (price * (1 + rate / 100)).quantize(CENT)
        amount = money(quantity * gross)
        units = [money(price), money(gross)]
        if layout == "PU TTC d'abord":
            units.reverse()
        text = f"{name} {quantity} {' '.join(units)} {amount}"
        return text, item(name, str(quantity), money(price), amount)
    if layout == "quantité à décimales":
        text = f"{name} {quantity},00 {money(price)} {columns}"
        return text, item(name, f"{quantity},00", money(price), money(net))
    if layout == "PU avant":
        text = f"{name} {money(price)} {quantity} {columns}"
        return text, item(name, str(quantity), money(price), money(net))
    amount = money(net + tax) if layout == "montant TTC" else money(net)
    text = f"{name} {quantity} {money(price)} {columns}"
    return text, item(name, str(quantity), money(price), amount)


def invoice(lines: list[RawLineItem], layout: str, rate: Decimal) -> RawInvoice:
    amounts = [Decimal((x.amount or "").rstrip(" €").replace(" ", "").replace(",", "."))
               for x in lines]  # fmt: skip
    gross = layout.startswith(("montant TTC", "PU TTC"))
    total = sum(amounts, Decimal(0)) * (1 if gross else 1 + rate / 100)
    subtotal = total / (1 + rate / 100)
    return RawInvoice(
        language="fr",
        currency="EUR",
        line_items=lines,
        tax_rate=f"{rate} %",
        subtotal=money(subtotal.quantize(CENT)),
        total=money(total.quantize(CENT)),
    )


@pytest.mark.parametrize("rate", [Decimal(20), Decimal(10), Decimal("5.5")])
@pytest.mark.parametrize(
    "layout",
    [
        "montant HT",
        "montant TTC",
        "PU TTC",
        "PU TTC d'abord",
        "PU avant",
        "quantité à décimales",
        "forfait",
        "prix au cent",
    ],
)
def test_a_perfect_reading_is_accepted_and_never_rewritten(layout: str, rate: Decimal) -> None:
    rng = random.Random(f"{layout}-{rate}")
    for _ in range(90):
        family = rng.choice(FAMILIES)
        count = rng.randint(2, 3)
        names = rng.choice(
            [
                rng.sample(family, count),
                [family[0]] * count,
                [rng.choice(f) for f in rng.sample(FAMILIES, count)],
            ]
        )
        rows = [
            printed(layout, n, rng.choice([1, 1, 2, 3, 4, 5, 10, 12]),
                    Decimal(rng.randint(450, 95000)) / 100, rate)
            for n in names
        ]  # fmt: skip
        raw = invoice([line for _, line in rows], layout, rate)
        page = document("\n".join(text for text, _ in rows))
        assert unit_price_from_row(raw, page) == (raw, []), [text for text, _ in rows]
        read = normalize(raw).invoice
        gaps = [line_gap(read, line) for line in read.line_items]
        assert layout == "prix au cent" or not any(gaps), (gaps, [text for text, _ in rows])


PAGES = {  # nom → mise en page, lignes imprimées, réécritures attendues au moins
    "mêmes mots": ("montant HT", [("Café en grains 1 kg", 2, "50"),
                                  ("Café en grains 500 g", 3, "40")], 100),
    "carton de 6, TTC": ("montant TTC", [("Bordeaux rouge 2019 carton de 6", 4, "125"),
                                         ("Bordeaux rouge 2020 carton de 6", 2, "130.50")], 0),
    "désignation répétée": ("montant HT", [("Prestation de conseil", 4, "388.54"),
                                           ("Prestation de conseil", 2, "628.38")], 100),
    "dimensions": ("montant HT", [("Vis bois 5 x 50", 4, "112"),
                                  ("Câble réseau RJ45 3 m", 3, "309.52")], 100),
    "prix avant": ("PU avant", [("Écran 27 pouces", 3, "625.97"),
                                ("Écran 24 pouces", 2, "388.54")], 100),
    "désignation incluse": ("montant HT", [("Câble réseau", 2, "55"),
                                           ("Câble réseau blindé", 3, "40")], 70),
    "nombre avant la quantité": ("quantité à décimales", [("Carte cadeau 50 €", 4, "50"),
                                                          ("Carte cadeau 30 €", 2, "30")], 0),
}  # fmt: skip


def misreadings(right: list[RawLineItem]) -> Iterator[list[RawLineItem]]:
    """Un ou deux champs remplacés par une valeur d'une autre case, un prix collé à sa quantité ou
    une désignation tronquée."""
    names = {x.description or "" for x in right}
    pools: dict[str, set[str]] = {
        "description": names | {" ".join(n.split()[:2]) for n in names},
        "quantity": {x.quantity or "" for x in right} | {"1"},
        "unit_price": {x.unit_price or "" for x in right}
        | {f"{x.quantity} {x.unit_price}" for x in right}
        | {x.amount or "" for x in right},
        "amount": {x.amount or "" for x in right},
    }
    cells = [(k, field) for k in range(len(right)) for field in pools]
    for count in (1, 2):
        for where in itertools.combinations(cells, count):
            choices = [sorted(pools[f] - {getattr(right[k], f)}) for k, f in where]
            for values in itertools.product(*choices):
                lines = list(right)
                for (k, field), value in zip(where, values, strict=True):
                    lines[k] = lines[k].model_copy(update={field: value})
                yield lines


def key(line: RawLineItem) -> tuple[str | None, ...]:
    prices = ((line.unit_price or "").rstrip(" €"), (line.amount or "").rstrip(" €"))
    return line.description, line.quantity, *prices


@pytest.mark.parametrize("name", PAGES)
def test_a_rewritten_line_is_always_a_printed_one(name: str) -> None:
    layout, cells, expected = PAGES[name]
    rate = Decimal(20)
    rows = [printed(layout, d, q, Decimal(p), rate) for d, q, p in cells]
    right = [line for _, line in rows]
    page = document("\n".join(text for text, _ in rows))
    truth = {key(line) for line in right}
    totals = invoice(right, layout, rate)
    rewritten = 0
    for lines in misreadings(right):
        fixed, _ = unit_price_from_row(totals.model_copy(update={"line_items": lines}), page)
        for own, before, after in zip(right, lines, fixed.line_items, strict=True):
            if after != before:
                rewritten += 1
                # Ses propres chiffres (la désignation a pu être tronquée), ou une autre ligne
                # imprimée tout entière.
                assert key(after)[1:] == key(own)[1:] or key(after) in truth, (before, after)
    assert rewritten >= expected, rewritten


@pytest.mark.parametrize("rate", [Decimal(0), Decimal(10), Decimal(20)])
@pytest.mark.parametrize("layout", ["montant HT", "montant TTC", "PU TTC", "PU avant"])
def test_a_value_of_another_line_never_passes(layout: str, rate: Decimal) -> None:
    """Quantité ou prix de la ligne voisine : corrigé d'après la rangée, ou refusé par la règle.
    Prix dans un rapport 1,1 ou 1,2 et quantités voisines, avec et sans TVA : ce qui trompait la
    tolérance « montant TTC »."""
    rng = random.Random(f"voisine {layout} {rate}")
    tried = 0
    for _ in range(150):
        base = Decimal(rng.choice([25, 50, 80, 100, 500]))
        cells = [
            (name, rng.choice([2, 3, 10, 11, 12]), base * rng.choice([10, 11, 12]) / 10)
            for name in ("Développement du site", "Astreinte de nuit")
        ]
        rows = [printed(layout, name, q, price, rate) for name, q, price in cells]
        right = [line for _, line in rows]
        page = document("\n".join(text for text, _ in rows))
        for field in ("quantity", "unit_price"):
            other = getattr(right[1], field)
            if other == getattr(right[0], field):
                continue
            lines = [right[0].model_copy(update={field: other}), right[1]]
            fixed, _ = unit_price_from_row(invoice(lines, layout, rate), page)
            read = normalize(fixed).invoice
            tried += 1
            if line_gap(read, read.line_items[0]) is not None:
                continue
            first = fixed.line_items[0]
            quantity, price = read.line_items[0].quantity, read.line_items[0].unit_price
            assert quantity is not None and price is not None
            # 12 × 50 lu pour 10 × 50 à 20 % : juste en HT, rien ne les distingue sur la ligne.
            net = quantity * price == read.line_items[0].amount
            assert key(first) == key(right[0]) or net, (first, rows[0][0])
    assert tried >= 150
