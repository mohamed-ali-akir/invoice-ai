"""Lot de mesure de B2 et B3 (GRILLE.md) : factures françaises synthétiques tirées d'une graine.

Usage : python scripts/lot_grille.py --seed S --n 150 --out data/eval-S

Chaque document `<id>.pdf` (ou `<id>.png` pour un scan dégradé) a sa vérité `<id>.truth.json`.
Composition visée (un document peut compter dans plusieurs quotas) : 45 % de scans dégradés,
30 % de gabarits inconnus tirés de la graine (`ood_seed`), 25 % de factures à plusieurs taux,
13 % d'avoirs ou d'acomptes, et au moins 30 anomalies plantées couvrant tous les types de B3.

Les gabarits inconnus sont tirés à neuf pour chaque graine : position des blocs, ordre, libellés,
police, colonnes, format des montants et des dates. Même graine, mêmes fichiers.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import random
from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import numpy as np
from faker import Faker
from PIL import Image, ImageFilter
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas
from stdnum import iban as std_iban
from stdnum import luhn
from stdnum.eu import vat as eu_vat

from invoice_ai.domain.models import RawInvoice, RawLineItem, RawParty, RawVatLine
from invoice_ai.synth.degrade import rasterize_first_page

CENT = Decimal("0.01")
RIGHT = 555.0
"""Marge droite de la page (points)."""

B3_TYPES = (
    "line_amount_changed",
    "invalid_vat",
    "near_future_date",
    "unknown_vendor_known_iban",
    "iban_near_known",
)
EXPECTED_ISSUES = {
    "line_amount_changed": ["line_amount_mismatch"],
    "invalid_vat": ["invalid_vat"],
    "near_future_date": ["date_in_future"],
    "unknown_vendor_known_iban": ["iban_of_other_vendor"],
    "iban_near_known": ["iban_like_other_vendor"],
}
"""Codes que le pipeline émet pour chaque anomalie (vérifié par tests/test_lot_grille.py)."""
NEEDS_PAID_VENDOR = frozenset({"unknown_vendor_known_iban", "iban_near_known"})
ALLOWED_BY_KIND = {
    "facture": frozenset(B3_TYPES),
    "acompte": frozenset(B3_TYPES),
    # Avoir : montants signés, et l'IBAN n'y sert pas à payer ; seuls les contrôles qui ne
    # dépendent ni du signe ni du paiement s'appliquent.
    "avoir": frozenset({"invalid_vat", "near_future_date"}),
}

SHARES = {"scan": 0.45, "ood": 0.30, "multi": 0.25, "avoir": 0.07, "acompte": 0.06}
ANOMALY_SHARE = 0.24
MIN_ANOMALIES = 30

PRODUCTS = {
    Decimal("20"): [
        "Maintenance du parc informatique",
        "Licence logicielle annuelle",
        "Prestation de conseil",
        "Hébergement serveur mensuel",
        "Formation utilisateurs (1 jour)",
        "Câbles réseau RJ45 3 m",
        "Écran 27 pouces",
        "Audit de sécurité",
    ],
    Decimal("10"): [
        "Travaux de rénovation des locaux",
        "Plateau-repas réunion",
        "Transport de personnes",
        "Nuitée hôtel Lyon",
    ],
    Decimal("5.5"): [
        "Fournitures alimentaires",
        "Eau minérale (carton de 6)",
        "Café en grains 1 kg",
        "Ouvrages techniques",
    ],
    Decimal("2.1"): ["Abonnement presse professionnelle", "Quotidien régional (abonnement)"],
}
CITIES = ["Lyon", "Paris", "Nantes", "Lille", "Bordeaux", "Grenoble", "Rennes", "Dijon"]
MONTHS = [
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
]
FONTS = {
    "helvetica": ("Helvetica", "Helvetica-Bold"),
    "times": ("Times-Roman", "Times-Bold"),
    "courier": ("Courier", "Courier-Bold"),
}
LABEL_CHOICES = {
    "number": ["N° de facture", "Facture n°", "Numéro", "Référence facture"],
    "date": ["Date", "Date de facture", "Date d'émission", "Émise le"],
    "due": ["Échéance", "Date d'échéance", "À régler avant le", "Date limite de paiement"],
    "po": ["Bon de commande", "Votre commande", "Réf. commande", "Votre référence"],
    "client": ["Facturé à", "Client", "Destinataire", "Adresse de facturation"],
    "subtotal": ["Total HT", "Montant HT", "Sous-total HT", "Total hors taxes"],
    "tax": ["TVA", "Montant TVA", "Total TVA"],
    "total": ["Total TTC", "Net à payer", "Montant TTC", "Total à payer"],
    "desc": ["Désignation", "Description", "Libellé", "Article"],
    "qty": ["Qté", "Quantité", "Qte"],
    "unit": ["PU HT", "Prix unitaire HT", "P.U. HT"],
    "amount": ["Montant HT", "Total HT ligne", "Total ligne HT"],
    "rate": ["TVA", "Taux", "Tx TVA"],
}


# --- Gabarits ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Layout:
    name: str
    font: str
    size: float
    vendor_side: str  # left, right, center
    title: str  # upper, capital, with_number
    band: bool
    blocks: tuple[str, ...]  # ordre de « meta » et « client »
    meta_style: str  # stacked, inline, grid
    client_side: str  # left, right
    labels: dict[str, str]
    columns: tuple[str, ...]  # après la désignation
    amount_style: str  # space_symbol, dot_code, bare
    date_style: str  # slash, dot, long
    totals_side: str  # left, right
    totals_box: bool
    breakdown_style: str  # table, rows
    bank_side: str  # footer, side
    gap: float


HOUSE = (
    Layout(
        name="maison-classique",
        font="helvetica",
        size=10,
        vendor_side="left",
        title="upper",
        band=False,
        blocks=("meta", "client"),
        meta_style="stacked",
        client_side="right",
        labels={k: v[0] for k, v in LABEL_CHOICES.items()},
        columns=("qty", "unit", "rate", "amount"),
        amount_style="space_symbol",
        date_style="slash",
        totals_side="right",
        totals_box=False,
        breakdown_style="table",
        bank_side="footer",
        gap=18,
    ),
    Layout(
        name="maison-bandeau",
        font="helvetica",
        size=9,
        vendor_side="left",
        title="capital",
        band=True,
        blocks=("client", "meta"),
        meta_style="inline",
        client_side="left",
        labels={k: v[1] for k, v in LABEL_CHOICES.items()},
        columns=("qty", "unit", "rate", "amount"),
        amount_style="space_symbol",
        date_style="slash",
        totals_side="right",
        totals_box=True,
        breakdown_style="rows",
        bank_side="footer",
        gap=16,
    ),
)
"""Gabarits connus : les mêmes pour toutes les graines (les documents hors `ood_seed`)."""


def ood_layouts(seed: int, count: int = 8) -> list[Layout]:
    """Gabarits inconnus tirés de la graine : un tirage différent à chaque graine."""
    rng = random.Random(f"ood-{seed}")
    layouts = []
    for k in range(count):
        middle = ["qty", "unit", "rate"]
        rng.shuffle(middle)
        layouts.append(
            Layout(
                name=f"ood-{seed}-{k}",
                font=rng.choice(sorted(FONTS)),
                size=rng.choice([8.5, 9, 9.5, 10, 10.5]),
                vendor_side=rng.choice(["left", "right", "center"]),
                title=rng.choice(["upper", "capital", "with_number"]),
                band=rng.random() < 0.4,
                blocks=tuple(rng.sample(["meta", "client"], 2)),
                meta_style=rng.choice(["stacked", "inline", "grid"]),
                client_side=rng.choice(["left", "right"]),
                labels={k2: rng.choice(v) for k2, v in LABEL_CHOICES.items()},
                columns=(*middle, "amount"),
                amount_style=rng.choice(["space_symbol", "dot_code", "bare"]),
                date_style=rng.choice(["slash", "dot", "long"]),
                totals_side=rng.choice(["left", "right"]),
                totals_box=rng.random() < 0.5,
                breakdown_style=rng.choice(["table", "rows"]),
                bank_side=rng.choice(["footer", "side"]),
                gap=rng.choice([14, 15, 16, 18, 20]),
            )
        )
    return layouts


def layout_from(data: dict[str, Any]) -> Layout:
    return Layout(**{**data, "blocks": tuple(data["blocks"]), "columns": tuple(data["columns"])})


# --- Formats -------------------------------------------------------------------------------------


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def fmt_amount(value: Decimal, style: str) -> str:
    sign = "-" if value < 0 else ""
    units, cents = f"{abs(value):.2f}".split(".")
    groups: list[str] = []
    while len(units) > 3:
        groups.insert(0, units[-3:])
        units = units[:-3]
    groups.insert(0, units)
    if style == "dot_code":
        return f"{sign}{'.'.join(groups)},{cents} EUR"
    if style == "bare":
        return f"{sign}{' '.join(groups)},{cents}"
    return f"{sign}{' '.join(groups)},{cents} €"


def fmt_date(value: date, style: str) -> str:
    if style == "dot":
        return value.strftime("%d.%m.%Y")
    if style == "long":
        return f"{value.day} {MONTHS[value.month - 1]} {value.year}"
    return value.strftime("%d/%m/%Y")


def fmt_rate(rate: Decimal) -> str:
    return f"{plain(rate).replace('.', ',')} %"


def fmt_iban(iban: str) -> str:
    return " ".join(iban[i : i + 4] for i in range(0, len(iban), 4))


def fmt_siren(siren: str) -> str:
    return f"{siren[:3]} {siren[3:6]} {siren[6:]}"


# --- Parties -------------------------------------------------------------------------------------


@dataclass
class Vendor:
    name: str
    address: str
    vat_id: str
    iban: str
    siren: str
    siret: str
    city: str
    prefix: str
    next_number: int


def siren_from(rng: random.Random) -> str:
    body = "".join(str(rng.randint(0, 9)) for _ in range(8))
    return body + luhn.calc_check_digit(body)


def siret_from(siren: str, rng: random.Random) -> str:
    body = siren + f"{rng.randint(1, 999):04d}"
    return body + luhn.calc_check_digit(body)


def french_vat(siren: str) -> str:
    return f"FR{(12 + 3 * (int(siren) % 97)) % 97:02d}{siren}"


def postal(fake: Faker) -> str:
    """Adresse sur une ligne, « rue, code postal ville » (« 12, rue … » devient « 12 rue … »)."""
    lines = str(fake.address()).splitlines()
    return ", ".join(line.replace(", ", " ") for line in lines)


def french_iban(fake: Faker) -> str:
    account = str(fake.iban())
    while not std_iban.is_valid(account):
        account = str(fake.iban())
    return account


def make_vendor(rng: random.Random, taken: set[str], year: int) -> Vendor:
    fake = Faker("fr_FR")
    fake.seed_instance(rng.randint(0, 10**9))
    name = str(fake.company())
    while name in taken:
        name = str(fake.company())
    if not any(form in name for form in ("SA", "SARL", "SAS", "EURL", "SNC")):
        name += rng.choice([" SAS", " SARL", " SA"])
    taken.add(name)
    siren = siren_from(rng)
    return Vendor(
        name=name,
        address=postal(fake),
        vat_id=french_vat(siren),
        iban=french_iban(fake),
        siren=siren,
        siret=siret_from(siren, rng),
        city=rng.choice(CITIES),
        prefix=rng.choice([f"FA-{year}-", f"F{year}", "FAC", f"{year}/"]),
        next_number=rng.randint(10, 900),
    )


def near_iban(iban: str, rng: random.Random, avoid: set[str]) -> str:
    """IBAN valide qui diffère de `iban` d'exactement deux chiffres (hors clé de contrôle)."""
    positions = [i for i, ch in enumerate(iban) if ch.isdigit() and i >= 4]
    while True:
        i, j = sorted(rng.sample(positions, 2))
        a = str((int(iban[i]) + rng.randint(1, 9)) % 10)
        b = str((int(iban[j]) + rng.randint(1, 9)) % 10)
        candidate = iban[:i] + a + iban[i + 1 : j] + b + iban[j + 1 :]
        if std_iban.is_valid(candidate) and candidate not in avoid:
            return candidate


def corrupt_vat(vat_id: str, rng: random.Random) -> str:
    """Change un chiffre du SIREN jusqu'à rendre le numéro de TVA invalide."""
    while True:
        pos = rng.randrange(4, len(vat_id))
        digit = str((int(vat_id[pos]) + rng.randint(1, 9)) % 10)
        candidate = vat_id[:pos] + digit + vat_id[pos + 1 :]
        if not eu_vat.is_valid(candidate):
            return candidate


# --- Documents -----------------------------------------------------------------------------------


@dataclass
class Line:
    description: str
    quantity: Decimal
    unit_price: Decimal
    rate: Decimal
    amount: Decimal


@dataclass
class Doc:
    id: str
    kind: str  # facture, avoir, acompte
    layout: Layout
    ood: bool
    vendor: Vendor
    customer: dict[str, str]
    number: str
    invoice_date: date
    due_date: date | None
    purchase_order: str | None
    lines: list[Line]
    refers_to: str | None = None
    refers_date: date | None = None
    quote: str | None = None
    negative: bool = False
    anomalies: list[str] = field(default_factory=list)
    iban: str = ""
    vat_id: str = ""

    def breakdown(self) -> list[tuple[Decimal, Decimal, Decimal]]:
        bases: dict[Decimal, Decimal] = {}
        for line in self.lines:
            bases[line.rate] = bases.get(line.rate, Decimal(0)) + line.amount
        return [(r, b, money(b * r / 100)) for r, b in sorted(bases.items(), reverse=True)]

    @property
    def subtotal(self) -> Decimal:
        return sum((line.amount for line in self.lines), Decimal(0))

    @property
    def tax(self) -> Decimal:
        return sum((amount for _, _, amount in self.breakdown()), Decimal(0))

    @property
    def total(self) -> Decimal:
        return self.subtotal + self.tax

    @property
    def multi(self) -> bool:
        return len({line.rate for line in self.lines}) > 1


def make_lines(rng: random.Random, multi: bool) -> list[Line]:
    if multi:
        rates = rng.sample(sorted(PRODUCTS), rng.choice([2, 2, 3]))
    else:
        rates = [rng.choice([Decimal("20"), Decimal("20"), Decimal("20"), Decimal("10")])]
    lines = []
    for i in range(rng.randint(max(2, len(rates)), 6)):
        rate = rates[i] if i < len(rates) else rng.choice(rates)
        qty = Decimal(rng.choice([1, 1, 2, 3, 4, 5, 10, 12]))
        unit = money(Decimal(rng.randint(450, 95000)) / 100)
        lines.append(Line(rng.choice(PRODUCTS[rate]), qty, unit, rate, money(qty * unit)))
    return lines


def plan(n: int, rng: random.Random) -> dict[str, set[int]]:
    """Indices de chaque quota, tirés au hasard sur tout le lot (les anomalies d'IBAN, qui
    exigent un fournisseur déjà payé, attendent son premier paiement : `pick_anomaly`)."""
    picks = {k: set(rng.sample(range(n), round(n * share))) for k, share in SHARES.items()}
    picks["acompte"] -= picks["avoir"]
    # Avoirs et acomptes n'ont qu'une ligne : les factures à plusieurs taux sont tirées ailleurs.
    others = [i for i in range(n) if i not in picks["avoir"] | picks["acompte"]]
    picks["multi"] = set(rng.sample(others, round(n * SHARES["multi"])))
    wanted = max(MIN_ANOMALIES if n >= 100 else len(B3_TYPES), round(n * ANOMALY_SHARE))
    picks["anomaly"] = set(rng.sample(range(n), min(n, wanted)))
    return picks


def build_lot(seed: int, n: int, ref: date) -> list[Doc]:
    rng = random.Random(seed)
    taken: set[str] = set()
    pool = [make_vendor(rng, taken, ref.year) for _ in range(10)]
    fake = Faker("fr_FR")
    fake.seed_instance(rng.randint(0, 10**9))
    customer_siren = siren_from(rng)
    customer = {
        "name": f"{fake.last_name()} {rng.choice(['Distribution', 'Industrie', 'Services'])} SAS",
        "address": postal(fake),
        "siren": customer_siren,
    }
    picks = plan(n, rng)
    ood = ood_layouts(seed)
    paid: list[Vendor] = []  # fournisseurs dont une facture propre est déjà passée
    issued: dict[str, list[Doc]] = {}
    queue: list[str] = []  # types restant à planter dans le tour en cours
    docs: list[Doc] = []
    for i in range(n):
        kind = "avoir" if i in picks["avoir"] else "acompte" if i in picks["acompte"] else "facture"
        vendor = rng.choice(pool)
        layout = rng.choice(ood) if i in picks["ood"] else rng.choice(HOUSE)
        lines = make_lines(rng, multi=i in picks["multi"])
        issued_on = ref - timedelta(days=rng.randint(2, 50))
        vendor.next_number += rng.randint(1, 6)
        doc = Doc(
            id=f"doc-{i + 1:04d}",
            kind=kind,
            layout=layout,
            ood=i in picks["ood"],
            vendor=vendor,
            customer=customer,
            number=f"{vendor.prefix}{vendor.next_number:05d}",
            invoice_date=issued_on,
            due_date=issued_on + timedelta(days=rng.choice([30, 30, 45, 60])),
            purchase_order=f"BC-{rng.randint(10000, 99999)}" if rng.random() < 0.4 else None,
            lines=lines,
            iban=vendor.iban,
            vat_id=vendor.vat_id,
        )
        if kind == "avoir":
            make_credit_note(doc, rng, issued.get(vendor.name, []), ref)
        elif kind == "acompte":
            make_deposit(doc, rng)
        if i in picks["anomaly"]:
            if not queue:
                queue = list(B3_TYPES)
                rng.shuffle(queue)
            anomaly = pick_anomaly(queue, kind, bool(paid))
            if anomaly is not None:
                plant(doc, anomaly, rng, paid, pool, taken, ref)
        if not doc.anomalies:
            if doc.vendor not in paid:
                paid.append(doc.vendor)
            issued.setdefault(vendor.name, []).append(doc)
        docs.append(doc)
    return docs


def pick_anomaly(queue: list[str], kind: str, anyone_paid: bool) -> str | None:
    """Premier type du tour applicable à ce document (retiré du tour) ; sinon un type applicable
    hors tour. Les anomalies d'IBAN attendent qu'un fournisseur ait été payé."""
    allowed = [
        a
        for a in B3_TYPES
        if a in ALLOWED_BY_KIND[kind] and (anyone_paid or a not in NEEDS_PAID_VENDOR)
    ]
    for anomaly in queue:
        if anomaly in allowed:
            queue.remove(anomaly)
            return anomaly
    return allowed[0] if allowed else None


def make_credit_note(doc: Doc, rng: random.Random, previous: list[Doc], ref: date) -> None:
    origin = rng.choice(previous) if previous else None
    doc.number = f"AV-{doc.number}"
    if origin is not None:
        doc.refers_to, doc.refers_date = origin.number, origin.invoice_date
        later = origin.invoice_date + timedelta(days=rng.randint(3, 20))
        doc.invoice_date = max(doc.invoice_date, min(later, ref))
    else:
        doc.refers_to = f"{doc.vendor.prefix}{doc.vendor.next_number - rng.randint(8, 40):05d}"
        doc.refers_date = doc.invoice_date - timedelta(days=rng.randint(10, 40))
    reasons = ["Retour marchandise", "Geste commercial", "Erreur de quantité facturée"]
    line = doc.lines[0]
    doc.lines = [replace(line, description=rng.choice(reasons))]
    if rng.random() < 0.5:
        doc.negative = True
        doc.lines = [replace(x, amount=-x.amount) for x in doc.lines]
    doc.due_date = None
    doc.purchase_order = None


def make_deposit(doc: Doc, rng: random.Random) -> None:
    doc.quote = f"D-{doc.invoice_date.year}-{rng.randint(100, 999)}"
    share = rng.choice([Decimal(30), Decimal(40), Decimal(50)])
    quoted = money(Decimal(rng.randint(150000, 2500000)) / 100)
    amount = money(quoted * share / 100)
    rate = Decimal(rng.choice(["20", "20", "10"]))
    doc.lines = [
        Line(
            f"Acompte de {plain(share)} % sur devis n° {doc.quote}",
            Decimal(1),
            amount,
            rate,
            amount,
        )
    ]
    doc.due_date = doc.invoice_date + timedelta(days=rng.choice([8, 15]))


def plant(
    doc: Doc,
    anomaly: str,
    rng: random.Random,
    paid: list[Vendor],
    pool: list[Vendor],
    taken: set[str],
    ref: date,
) -> None:
    if anomaly == "line_amount_changed":
        line = rng.choice(doc.lines)
        delta = Decimal(rng.choice([1, -1])) * money(Decimal(rng.randint(500, 9000)) / 100)
        if line.amount + delta <= 0:
            delta = abs(delta)
        line.amount += delta
    elif anomaly == "invalid_vat":
        doc.vat_id = corrupt_vat(doc.vat_id, rng)
    elif anomaly == "near_future_date":
        doc.invoice_date = ref + timedelta(days=rng.randint(2, 9))
        doc.due_date = doc.invoice_date + timedelta(days=30)
    elif anomaly in ("unknown_vendor_known_iban", "iban_near_known"):
        known = rng.choice(paid)
        stranger = make_vendor(rng, taken, ref.year)
        doc.vendor, doc.vat_id = stranger, stranger.vat_id
        doc.number = f"{stranger.prefix}{stranger.next_number:05d}"
        if anomaly == "unknown_vendor_known_iban":
            doc.iban = known.iban
        else:
            every = {v.iban for v in pool} | {v.iban for v in paid}
            doc.iban = near_iban(known.iban, rng, every)
    else:
        raise ValueError(f"anomalie inconnue : {anomaly}")
    doc.anomalies.append(anomaly)


# --- Vérité --------------------------------------------------------------------------------------


def title_text(doc: Doc) -> str:
    if doc.kind == "avoir":
        return "AVOIR"
    if doc.kind == "acompte":
        return "FACTURE D'ACOMPTE"
    style = doc.layout.title
    if style == "capital":
        return "Facture"
    if style == "with_number":
        return f"FACTURE N° {doc.number}"
    return "FACTURE"


def truth_of(doc: Doc, seed: int, ref: date) -> dict[str, Any]:
    s = str
    return {
        "id": doc.id,
        "document_type": doc.kind,
        "template": doc.layout.name,
        "ood_seed": seed if doc.ood else None,
        "layout": asdict(doc.layout),
        "language": "fr",
        "invoice_number": doc.number,
        "refers_to": doc.refers_to,
        "refers_date": doc.refers_date.isoformat() if doc.refers_date else None,
        "invoice_date": doc.invoice_date.isoformat(),
        "due_date": doc.due_date.isoformat() if doc.due_date else None,
        "currency": "EUR",
        "vendor": {
            "name": doc.vendor.name,
            "address": doc.vendor.address,
            "vat_id": doc.vat_id,
            "iban": doc.iban,
            "siren": doc.vendor.siren,
            "siret": doc.vendor.siret,
            "rcs": f"RCS {doc.vendor.city} {fmt_siren(doc.vendor.siren)}",
        },
        "customer": dict(doc.customer),
        "purchase_order": doc.purchase_order,
        "quote": doc.quote,
        "lines": [
            {
                "description": x.description,
                "quantity": s(x.quantity),
                "unit_price": s(x.unit_price),
                "rate": s(x.rate),
                "amount": s(x.amount),
            }
            for x in doc.lines
        ],
        "tax_breakdown": [
            {"rate": s(r), "base": s(b), "amount": s(a)} for r, b, a in doc.breakdown()
        ],
        "subtotal": s(doc.subtotal),
        "tax_amount": s(doc.tax),
        "total": s(doc.total),
        "anomalies": list(doc.anomalies),
        "expected_issues": sorted({c for a in doc.anomalies for c in EXPECTED_ISSUES[a]}),
        "ref_date": ref.isoformat(),
    }


def oracle_raw(truth: dict[str, Any]) -> RawInvoice:
    """Ce qu'un lecteur parfait recopierait du document (chaînes telles qu'imprimées)."""
    lay = layout_from(truth["layout"])

    def amt(value: str) -> str:
        return fmt_amount(Decimal(value), lay.amount_style)

    def day(value: str | None) -> str | None:
        return fmt_date(date.fromisoformat(value), lay.date_style) if value else None

    vendor = truth["vendor"]
    breakdown = truth["tax_breakdown"]
    multi = len(breakdown) > 1
    kind = truth["document_type"]
    return RawInvoice(
        language="fr",
        document_type={"avoir": "Avoir", "acompte": "Facture d'acompte"}.get(kind, "Facture"),
        invoice_number=truth["invoice_number"],
        refers_to=truth["refers_to"],
        invoice_date=day(truth["invoice_date"]),
        due_date=day(truth["due_date"]),
        currency="EUR",
        vendor=RawParty(
            name=vendor["name"],
            address=vendor["address"],
            vat_id=vendor["vat_id"],
            iban=fmt_iban(vendor["iban"]),
            siren=fmt_siren(vendor["siren"]),
            rcs=vendor["rcs"],
        ),
        customer=RawParty(
            name=truth["customer"]["name"],
            address=truth["customer"]["address"],
            siren=fmt_siren(truth["customer"]["siren"]),
        ),
        subtotal=amt(truth["subtotal"]),
        tax_rate=None if multi else fmt_rate(Decimal(breakdown[0]["rate"])),
        tax_amount=amt(truth["tax_amount"]),
        total=amt(truth["total"]),
        amount_due=amt(truth["total"]) if kind == "acompte" else None,
        purchase_order=truth["purchase_order"],
        line_items=[
            RawLineItem(
                description=x["description"],
                quantity=plain(Decimal(x["quantity"])),
                unit_price=amt(x["unit_price"]),
                amount=amt(x["amount"]),
            )
            for x in truth["lines"]
        ],
        vat_breakdown=[
            RawVatLine(
                base=amt(b["base"]), rate=fmt_rate(Decimal(b["rate"])), amount=amt(b["amount"])
            )
            for b in breakdown
        ]
        if multi
        else [],
        late_penalty="trois fois le taux d'intérêt légal",
        recovery_fee=fmt_amount(Decimal(40), lay.amount_style),
        early_payment_discount="néant",
        operation_category="prestations de services",
    )


# --- Rendu ---------------------------------------------------------------------------------------


class Pen:
    def __init__(self, canvas: Canvas, layout: Layout) -> None:
        self.c = canvas
        self.regular, self.bold = FONTS[layout.font]
        self.size = layout.size

    def width(self, value: str, *, bold: bool = False, delta: float = 0) -> float:
        font = self.bold if bold else self.regular
        return float(stringWidth(value, font, self.size + delta))

    def text(
        self,
        x: float,
        y: float,
        value: str,
        *,
        bold: bool = False,
        delta: float = 0,
        limit: float = RIGHT,
    ) -> None:
        """Écrit `value` à partir de `x`, en réduisant la taille pour ne pas dépasser `limit`."""
        while delta > -4 and x + self.width(value, bold=bold, delta=delta) > limit:
            delta -= 0.5
        self.c.setFont(self.bold if bold else self.regular, self.size + delta)
        self.c.drawString(x, y, value)

    def right(self, x: float, y: float, value: str, *, bold: bool = False) -> None:
        self.c.setFont(self.bold if bold else self.regular, self.size)
        self.c.drawRightString(x, y, value)


def render(doc: Doc, path: Path) -> None:
    lay = doc.layout
    c = Canvas(
        str(path), pagesize=A4, invariant=1
    )  # sans date de création : même graine, mêmes octets
    c.setTitle(f"{title_text(doc)} {doc.number}")
    pen = Pen(c, lay)
    amt = lambda v: fmt_amount(v, lay.amount_style)  # noqa: E731
    day = lambda d: fmt_date(d, lay.date_style)  # noqa: E731

    # En-tête fournisseur
    if lay.band:
        c.setFillGray(0.9)
        c.rect(30, 752, 535, 70, stroke=0, fill=1)
        c.setFillGray(0)
    vx = {"left": 40.0, "right": 330.0, "center": 200.0}[lay.vendor_side]
    vlimit = 320.0 if lay.vendor_side == "left" else RIGHT
    pen.text(vx, 800, doc.vendor.name, bold=True, delta=3, limit=vlimit)
    vy = 786.0
    for part in doc.vendor.address.split(", "):
        pen.text(vx, vy, part, delta=-1, limit=vlimit)
        vy -= 11
    pen.text(vx, vy, f"SIRET {doc.vendor.siret}", delta=-1, limit=vlimit)
    tx = 330.0 if lay.vendor_side == "left" else 40.0
    ty, tlimit = (728.0, RIGHT) if lay.vendor_side == "center" else (798.0, tx + 280)
    pen.text(tx, ty, title_text(doc), bold=True, delta=8, limit=min(tlimit, RIGHT))

    # Blocs méta et client, dans l'ordre du gabarit
    number_label = "Numéro d'avoir" if doc.kind == "avoir" else lay.labels["number"]
    meta = [(number_label, doc.number), (lay.labels["date"], day(doc.invoice_date))]
    if doc.due_date:
        meta.append((lay.labels["due"], day(doc.due_date)))
    if doc.purchase_order:
        meta.append((lay.labels["po"], doc.purchase_order))
    y = 700.0
    for block in lay.blocks:
        y = draw_meta(pen, meta, lay, y) if block == "meta" else draw_client(pen, doc, lay, y)
        y -= 12
    if doc.kind == "avoir":
        assert doc.refers_to and doc.refers_date
        pen.text(
            40, y, f"Avoir sur facture n° {doc.refers_to} du {day(doc.refers_date)}", bold=True
        )
        y -= 14
        pen.text(40, y, "Montants à déduire de votre compte fournisseur.", delta=-1)
        y -= 16
    if doc.kind == "acompte":
        pen.text(40, y, f"Acompte à la commande suivant votre accord sur le devis {doc.quote}.")
        y -= 16
    if lay.amount_style == "bare":
        pen.text(40, y, "Montants exprimés en euros (EUR).", delta=-1)
        y -= 14

    y = draw_table(pen, doc, lay, y - 10, amt)
    y = draw_totals(pen, doc, lay, y - 16, amt)

    # Banque et mentions légales
    bx, by = (40.0, 150.0) if lay.bank_side == "footer" else (330.0, max(min(y - 20, 300.0), 150.0))
    pen.text(bx, by, "Coordonnées bancaires", bold=True, delta=-1)
    pen.text(bx, by - 12, f"IBAN : {fmt_iban(doc.iban)}", delta=-1)
    pen.text(bx, by - 24, f"N° TVA intracommunautaire : {doc.vat_id}", delta=-1)
    legal = [
        f"{doc.vendor.name} - capital de 10 000 € - RCS {doc.vendor.city} {fmt_siren(doc.vendor.siren)}",
        "Pénalités de retard : trois fois le taux d'intérêt légal. Escompte pour paiement anticipé : néant.",
        f"Indemnité forfaitaire pour frais de recouvrement : {fmt_amount(Decimal(40), lay.amount_style)}."
        " Catégorie d'opération : prestations de services.",
    ]
    c.setFont(pen.regular, 6.5)
    for k, text in enumerate(legal):
        c.drawString(40, 70 - k * 9, text)
    c.showPage()
    c.save()


def draw_meta(pen: Pen, meta: list[tuple[str, str]], lay: Layout, y: float) -> float:
    x0 = 40.0 if lay.client_side == "right" else 330.0
    if lay.meta_style == "inline":
        x = 40.0
        for label, value in meta:
            item = f"{label} : {value}"
            w = pen.width(item, delta=-0.5)
            if x > 40 and x + w > RIGHT:
                x, y = 40.0, y - 13
            pen.text(x, y, item, delta=-0.5)
            x += w + 22
        return y - 14
    if lay.meta_style == "grid":
        x = 40.0
        for label, value in meta:
            w = max(pen.width(label, delta=-2), pen.width(value, bold=True))
            if x > 40 and x + w > RIGHT:
                x, y = 40.0, y - 28
            pen.text(x, y, label, delta=-2)
            pen.text(x, y - 12, value, bold=True)
            x += w + 24
        return y - 26
    for label, value in meta:
        pen.text(x0, y, f"{label} : {value}")
        y -= 13
    return y


def draw_client(pen: Pen, doc: Doc, lay: Layout, y: float) -> float:
    x = 330.0 if lay.client_side == "right" else 40.0
    pen.text(x, y, lay.labels["client"], bold=True)
    pen.text(x, y - 13, doc.customer["name"])
    for k, part in enumerate(doc.customer["address"].split(", ")):
        pen.text(x, y - 25 - k * 11, part, delta=-1)
    y = y - 25 - len(doc.customer["address"].split(", ")) * 11
    pen.text(x, y, f"SIREN client : {fmt_siren(doc.customer['siren'])}", delta=-1)
    return y - 13


def draw_table(pen: Pen, doc: Doc, lay: Layout, y: float, amt: Any) -> float:
    rows = [
        {
            "qty": plain(line.quantity),
            "unit": amt(line.unit_price),
            "rate": fmt_rate(line.rate),
            "amount": amt(line.amount),
        }
        for line in doc.lines
    ]
    # Colonnes alignées à droite, de la marge vers la gauche, chacune aussi large que son contenu.
    xs: dict[str, float] = {}
    edge = RIGHT
    for col in reversed(lay.columns):
        xs[col] = edge
        widest = max([pen.width(lay.labels[col], bold=True)] + [pen.width(r[col]) for r in rows])
        edge -= widest + 14
    pen.text(40, y, lay.labels["desc"], bold=True, limit=edge)
    for col in lay.columns:
        pen.right(xs[col], y, lay.labels[col], bold=True)
    pen.c.line(40, y - 4, RIGHT, y - 4)
    y -= lay.gap
    for line, cells in zip(doc.lines, rows, strict=True):
        pen.text(40, y, line.description, limit=edge)
        for col in lay.columns:
            pen.right(xs[col], y, cells[col])
        y -= lay.gap
    pen.c.line(40, y + lay.gap - 6, 555, y + lay.gap - 6)
    return y


def draw_totals(pen: Pen, doc: Doc, lay: Layout, y: float, amt: Any) -> float:
    lx, rx = (300.0, RIGHT) if lay.totals_side == "right" else (40.0, 295.0)
    breakdown = doc.breakdown()
    rows: list[tuple[str, str, bool]] = [(lay.labels["subtotal"], amt(doc.subtotal), False)]
    if len(breakdown) > 1:
        if lay.breakdown_style == "table":
            pen.text(lx, y, "Taux", bold=True, delta=-1)
            pen.right(lx + 130, y, "Base HT", bold=True)
            pen.right(rx, y, "TVA due", bold=True)
            y -= 13
            for rate, base, tax in breakdown:
                pen.text(lx, y, fmt_rate(rate), delta=-1)
                pen.right(lx + 130, y, amt(base))
                pen.right(rx, y, amt(tax))
                y -= 13
            y -= 6
        else:
            for rate, base, tax in breakdown:
                rows.append((f"TVA {fmt_rate(rate)} sur {amt(base)}", amt(tax), False))
        tax_label = "Total TVA" if lay.labels["tax"] == "TVA" else lay.labels["tax"]
        rows.append((tax_label, amt(doc.tax), False))
    else:
        rows.append((f"{lay.labels['tax']} {fmt_rate(breakdown[0][0])}", amt(doc.tax), False))
    rows.append((lay.labels["total"], amt(doc.total), True))
    if doc.kind == "acompte":
        rows.append(("Net à payer", amt(doc.total), True))
    top = y
    for label, value, bold in rows:
        pen.right(rx, y, value, bold=bold)
        pen.text(lx, y, label, bold=bold, limit=rx - pen.width(value, bold=bold) - 10)
        y -= 16
    if lay.totals_box:
        pen.c.rect(lx - 6, y + 10, rx - lx + 12, top - y + 2)
    return y


# --- Lot -----------------------------------------------------------------------------------------


MIN_SEVERITY = 0.5
"""Plancher de sévérité d'un scan du lot : en dessous, le « scan » est presque un rendu propre."""


def _perspective_coeffs(
    target: list[tuple[float, float]], source: list[tuple[float, float]]
) -> list[float]:
    """Coefficients de `Image.transform(PERSPECTIVE)` qui envoient `target` sur `source`."""
    rows = []
    for (x, y), (u, v) in zip(target, source, strict=True):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y])
    rhs = np.array([c for point in source for c in point], dtype=float)
    return [float(c) for c in np.linalg.solve(np.array(rows, dtype=float), rhs)]


def scan_degrade(
    pdf_path: Path, out_path: Path, rng: random.Random, severity: float
) -> dict[str, Any]:
    """Scan ou photo de téléphone d'une facture imprimée, propre au lot (plus dur que la
    dégradation du générateur `synth`) : DPI 100 à 200, perspective, rotation jusqu'à ±4°,
    éclairage inégal ou ombre, taches et pli, bord recadré, bruit, flou, double JPEG.

    `severity` va de 0,5 (scan médiocre) à 1 (photo abîmée, encore lisible par un humain).
    Renvoie les paramètres réellement appliqués.
    """
    if severity < MIN_SEVERITY:
        raise ValueError(f"sévérité {severity} sous le plancher {MIN_SEVERITY}")
    dpi = round(200 - 100 * severity * rng.uniform(0.7, 1.0))
    image = rasterize_first_page(pdf_path, dpi)
    w, h = image.size

    # Perspective : les coins de la feuille vus de biais (points sources hors de l'image, la
    # page rétrécit dans le cadre sans rien perdre).
    reach = 0.035 * severity
    shift = [
        (rng.uniform(0, reach) * w, rng.uniform(0, reach) * h) for _ in range(4)
    ]  # haut-gauche, haut-droit, bas-droit, bas-gauche
    corners = [(0.0, 0.0), (float(w), 0.0), (float(w), float(h)), (0.0, float(h))]
    signs = [(-1, -1), (1, -1), (1, 1), (-1, 1)]
    source = [
        (cx + sx * dx, cy + sy * dy)
        for (cx, cy), (sx, sy), (dx, dy) in zip(corners, signs, shift, strict=True)
    ]
    coeffs = _perspective_coeffs(corners, source)
    image = image.transform(
        (w, h), Image.Transform.PERSPECTIVE, coeffs, Image.Resampling.BICUBIC, fillcolor=255
    )
    angle = rng.uniform(-4.0, 4.0) * severity
    image = image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)

    # Recadrage d'un bord (au plus 3 % : les marges de la facture sont plus larges).
    edge = rng.choice(["haut", "bas", "gauche", "droite"])
    cut = rng.uniform(0.01, 0.03) * severity
    w, h = image.size
    box = {
        "haut": (0, int(h * cut), w, h),
        "bas": (0, 0, w, h - int(h * cut)),
        "gauche": (int(w * cut), 0, w, h),
        "droite": (0, 0, w - int(w * cut), h),
    }[edge]
    image = image.crop(box)

    array = np.asarray(image, dtype=np.float64)
    h, w = array.shape
    yy, xx = np.mgrid[0:h, 0:w]
    # Éclairage : dégradé dans une direction tirée, plus une ombre portée sur un bord.
    theta = rng.uniform(0, 2 * math.pi)
    ramp = (xx / w) * math.cos(theta) + (yy / h) * math.sin(theta)
    ramp = (ramp - ramp.min()) / max(float(np.ptp(ramp)), 1e-9)
    light = 1.0 - 0.30 * severity * ramp
    shadow = rng.uniform(0.15, 0.35)
    if rng.random() < 0.5:
        light *= np.where(xx < w * shadow, 1.0 - 0.18 * severity * (1 - xx / (w * shadow)), 1.0)
    else:
        light *= np.where(yy < h * shadow, 1.0 - 0.18 * severity * (1 - yy / (h * shadow)), 1.0)
    array = array * light
    # Taches (café, doigts) : assombrissent sans masquer le texte.
    stains = rng.randint(1, 3)
    np_rng = np.random.default_rng(rng.randint(0, 2**31))
    for _ in range(stains):
        cx, cy = rng.uniform(0.1, 0.9) * w, rng.uniform(0.1, 0.9) * h
        r = rng.uniform(0.03, 0.08) * w
        blob = np.exp(-(((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * r * r)))
        array = array * (1 - 0.22 * severity * blob)
    # Pli horizontal : fine ligne sombre et léger écart d'éclairage de part et d'autre.
    fold = int(h * rng.uniform(0.3, 0.7))
    array[fold:, :] *= 1 - 0.05 * severity
    array[max(fold - 1, 0) : fold + 2, :] *= 1 - 0.25 * severity
    noise_sigma = 8 + 14 * severity
    array = array + np_rng.normal(0, noise_sigma, array.shape)
    image = Image.fromarray(np.clip(array, 0, 255).astype(np.uint8))

    blur = 1.3 * severity * rng.uniform(0.6, 1.0) * dpi / 200
    image = image.filter(ImageFilter.GaussianBlur(radius=blur))

    first_q = int(75 - 30 * severity)
    second_q = int(first_q - rng.uniform(5, 15))
    for quality in (first_q, second_q):
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality)
        buffer.seek(0)
        image = Image.open(buffer).convert("L")
    image.save(out_path)
    return {
        "generator": "lot_grille",
        "severity": round(severity, 3),
        "dpi": dpi,
        "perspective": [[round(dx, 1), round(dy, 1)] for dx, dy in shift],
        "angle": round(angle, 2),
        "crop": {"edge": edge, "share": round(cut, 4)},
        "light_drop": round(0.30 * severity, 3),
        "stains": stains,
        "fold_row": fold,
        "noise_sigma": round(noise_sigma, 1),
        "blur": round(blur, 2),
        "jpeg_quality": [first_q, second_q],
    }


def ref_for(seed: int) -> date:
    """Date du jour du lot, tirée de la graine dans une fenêtre de deux ans."""
    return date(2025, 1, 1) + timedelta(days=random.Random(f"ref-{seed}").randrange(730))


def planned(seed: int, n: int, ref: date | None = None) -> list[tuple[Doc, bool]]:
    """Documents du lot et, pour chacun, s'il sera dégradé en scan (sans rien dessiner)."""
    scans = plan_scans(seed, n)
    lot_ref = ref or ref_for(seed)
    return [(doc, i in scans) for i, doc in enumerate(build_lot(seed, n, lot_ref))]


def write_lot(seed: int, n: int, out: Path, ref: date | None = None) -> list[dict[str, Any]]:
    out.mkdir(parents=True, exist_ok=True)
    lot_ref = ref or ref_for(seed)
    degrade_rng = random.Random(f"scan-{seed}")
    truths = []
    for doc, scan in planned(seed, n, lot_ref):
        pdf = out / f"{doc.id}.pdf"
        render(doc, pdf)
        truth = truth_of(doc, seed, lot_ref)
        if scan:
            png = out / f"{doc.id}.png"
            severity = degrade_rng.uniform(MIN_SEVERITY, 1.0)
            truth["scan"] = scan_degrade(pdf, png, degrade_rng, severity)
            pdf.unlink()
            truth["file"] = png.name
        else:
            truth["scan"] = None
            truth["file"] = pdf.name
        (out / f"{doc.id}.truth.json").write_text(
            json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
        )
        truths.append(truth)
    return truths


def plan_scans(seed: int, n: int) -> set[int]:
    return set(random.Random(f"scans-{seed}").sample(range(n), round(n * SHARES["scan"])))


def composition(truths: list[dict[str, Any]], seed: int) -> dict[str, Any]:
    """Recompte la composition comme `scripts/grille.py` (un document dans plusieurs quotas)."""
    anomalies = [a for t in truths for a in t["anomalies"]]
    return {
        "documents": len(truths),
        "scan": sum(bool(t.get("scan")) for t in truths),
        "ood": sum(t.get("ood_seed") == seed for t in truths),
        "multi_taux": sum(len({x["rate"] for x in t["tax_breakdown"]}) > 1 for t in truths),
        "avoir_acompte": sum(t["document_type"] in ("avoir", "acompte") for t in truths),
        "documents_anomalie": sum(bool(t["anomalies"]) for t in truths),
        "types": {a: anomalies.count(a) for a in B3_TYPES},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--n", type=int, default=150)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    truths = write_lot(args.seed, args.n, Path(args.out))
    print(json.dumps(composition(truths, args.seed), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
