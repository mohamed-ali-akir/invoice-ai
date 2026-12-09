"""Génère le contenu d'une facture synthétique et sa vérité terrain.

La vérité terrain décrit ce qui est *imprimé* sur le document (y compris les erreurs plantées),
plus la liste des anomalies que le système doit signaler.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from faker import Faker
from stdnum import iban as std_iban
from stdnum import luhn
from stdnum.eu import vat as eu_vat
from stdnum.gb import vat as gb_vat

Language = Literal["fr", "en"]

ANOMALIES = (
    "total_mismatch",
    "line_sum_mismatch",
    "missing_invoice_number",
    "invalid_vat",
    "invalid_iban",
    "due_before_issue",
    "ambiguous_date",
    "duplicate",
)

CENT = Decimal("0.01")

PRODUCTS = {
    "fr": [
        "Prestation de conseil",
        "Licence logicielle annuelle",
        "Maintenance serveur",
        "Développement sur mesure",
        "Formation utilisateurs",
        "Hébergement cloud",
        "Fournitures de bureau",
        "Audit de sécurité",
        "Support technique",
        "Ramettes papier A4",
    ],
    "en": [
        "Consulting services",
        "Annual software license",
        "Server maintenance",
        "Custom development",
        "User training",
        "Cloud hosting",
        "Office supplies",
        "Security audit",
        "Technical support",
        "Printer paper A4",
    ],
}


@dataclass
class Party:
    name: str
    address: str
    vat_id: str | None = None
    iban: str | None = None


@dataclass
class Line:
    description: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal


@dataclass
class SynthInvoice:
    """Une facture synthétique : contenu imprimé + métadonnées de génération."""

    id: str
    language: Language
    country: Literal["FR", "GB", "US"]
    template: str
    date_style: Literal["fr_numeric", "en_long", "iso", "us_numeric", "gb_numeric"]
    invoice_number: str | None
    invoice_date: date
    due_date: date | None
    currency: str
    vendor: Party
    customer: Party
    lines: list[Line]
    subtotal: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    total: Decimal
    purchase_order: str | None
    anomalies: list[str] = field(default_factory=list)

    def truth(self) -> dict[str, Any]:
        """Vérité terrain sérialisable en JSON (dates ISO, montants en chaînes)."""
        raw = asdict(self)

        def conv(value: Any) -> Any:
            if isinstance(value, Decimal):
                return str(value)
            if isinstance(value, date):
                return value.isoformat()
            if isinstance(value, dict):
                return {k: conv(v) for k, v in value.items()}
            if isinstance(value, list):
                return [conv(v) for v in value]
            return value

        converted: dict[str, Any] = conv(raw)
        return converted

    @classmethod
    def from_truth(cls, data: dict[str, Any]) -> SynthInvoice:
        """Inverse de `truth()` (les clés en plus, comme `file` ou `scan`, sont ignorées)."""

        def day(value: str | None) -> date | None:
            return date.fromisoformat(value) if value else None

        issued = day(data["invoice_date"])
        assert issued is not None
        return cls(
            id=data["id"],
            language=data["language"],
            country=data["country"],
            template=data["template"],
            date_style=data["date_style"],
            invoice_number=data["invoice_number"],
            invoice_date=issued,
            due_date=day(data["due_date"]),
            currency=data["currency"],
            vendor=Party(**data["vendor"]),
            customer=Party(**data["customer"]),
            lines=[
                Line(
                    description=line["description"],
                    quantity=Decimal(line["quantity"]),
                    unit_price=Decimal(line["unit_price"]),
                    amount=Decimal(line["amount"]),
                )
                for line in data["lines"]
            ],
            subtotal=Decimal(data["subtotal"]),
            tax_rate=Decimal(data["tax_rate"]),
            tax_amount=Decimal(data["tax_amount"]),
            total=Decimal(data["total"]),
            purchase_order=data["purchase_order"],
            anomalies=list(data["anomalies"]),
        )


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def french_vat(rng: random.Random) -> str:
    siren_body = "".join(str(rng.randint(0, 9)) for _ in range(8))
    siren = siren_body + luhn.calc_check_digit(siren_body)
    key = (12 + 3 * (int(siren) % 97)) % 97
    return f"FR{key:02d}{siren}"


def uk_vat(rng: random.Random) -> str:
    digits = [rng.randint(0, 9) for _ in range(7)]
    weighted = sum(w * d for w, d in zip(range(8, 1, -1), digits, strict=True))
    check = (-weighted) % 97
    return "GB" + "".join(map(str, digits)) + f"{check:02d}"


def corrupt_digit(value: str, rng: random.Random) -> str:
    """Change un chiffre (hors préfixe pays)."""
    positions = [i for i, ch in enumerate(value) if ch.isdigit() and i >= 4]
    pos = rng.choice(positions)
    new_digit = str((int(value[pos]) + rng.randint(1, 8)) % 10)
    return value[:pos] + new_digit + value[pos + 1 :]


def is_valid_vat(value: str) -> bool:
    return bool(gb_vat.is_valid(value) if value.startswith("GB") else eu_vat.is_valid(value))


def corrupt_until_invalid(value: str, rng: random.Random, is_valid: Callable[[str], bool]) -> str:
    """Change un chiffre jusqu'à casser la somme de contrôle (certaines modifications la gardent
    valide, par exemple le second schéma modulo 97 des TVA britanniques)."""
    corrupted = corrupt_digit(value, rng)
    while is_valid(corrupted):
        corrupted = corrupt_digit(value, rng)
    return corrupted


def make_vendor(rng: random.Random, country: str) -> Party:
    locale = {"FR": "fr_FR", "GB": "en_GB", "US": "en_US"}[country]
    fake = Faker(locale)
    fake.seed_instance(rng.randint(0, 10**9))
    name = fake.company()
    suffix = {"FR": " SAS", "GB": " Ltd", "US": " Inc."}[country]
    legal_forms = ("SAS", "SA", "SARL", "Ltd", "LLC", "Inc", "PLC", "Group", "and Sons")
    if not any(form in name for form in legal_forms):
        name += suffix
    address = fake.address().replace("\n", ", ")
    vat_id = {"FR": french_vat, "GB": uk_vat}.get(country, lambda _r: None)(rng)
    account = fake.iban() if country != "US" else None
    while account is not None and not std_iban.is_valid(account):
        account = fake.iban()
    return Party(name=name, address=address, vat_id=vat_id, iban=account)


def make_customer(rng: random.Random, country: str) -> Party:
    locale = {"FR": "fr_FR", "GB": "en_GB", "US": "en_US"}[country]
    fake = Faker(locale)
    fake.seed_instance(rng.randint(0, 10**9))
    return Party(name=fake.company(), address=fake.address().replace("\n", ", "))


@dataclass
class VendorProfile:
    party: Party
    country: Literal["FR", "GB", "US"]
    prefix: str
    next_number: int


def make_vendor_pool(rng: random.Random, size: int = 8) -> list[VendorProfile]:
    countries: list[Literal["FR", "GB", "US"]] = ["FR", "FR", "FR", "GB", "GB", "US", "US", "FR"]
    pool: list[VendorProfile] = []
    for i in range(size):
        country = countries[i % len(countries)]
        party = make_vendor(rng, country)
        while any(p.party.name == party.name for p in pool):
            party = make_vendor(rng, country)
        prefix = rng.choice(["FAC", "INV", "F", "", "2026-"])
        pool.append(
            VendorProfile(
                party=party,
                country=country,
                prefix=prefix,
                next_number=rng.randint(100, 9000),
            )
        )
    return pool


def tax_rate_for(country: str, rng: random.Random) -> Decimal:
    if country == "FR":
        return Decimal(rng.choice(["20", "20", "20", "10", "5.5"]))
    if country == "GB":
        return Decimal("20")
    return Decimal(rng.choice(["0", "6", "7.25", "8.875"]))


def build_invoice(
    index: int,
    rng: random.Random,
    pool: list[VendorProfile],
    issued: list[SynthInvoice],
    ref_date: date,
    anomalies: list[str],
) -> SynthInvoice:
    """Construit une facture ; plante la première anomalie de `anomalies` applicable."""
    profile = rng.choice(pool)
    country = profile.country
    language: Language = "fr" if country == "FR" else "en"
    currency = {"FR": "EUR", "GB": "GBP", "US": "USD"}[country]

    lines = []
    for _ in range(rng.randint(1, 5)):
        qty = Decimal(rng.choice([1, 1, 2, 3, 5, 10, 12, 20]))
        unit = money(Decimal(rng.randint(500, 90000)) / 100)
        lines.append(
            Line(
                description=rng.choice(PRODUCTS[language]),
                quantity=qty,
                unit_price=unit,
                amount=money(qty * unit),
            )
        )
    subtotal = money(sum((line.amount for line in lines), Decimal(0)))
    rate = tax_rate_for(country, rng)
    tax = money(subtotal * rate / 100)
    total = money(subtotal + tax)

    invoice_date = ref_date - timedelta(days=rng.randint(1, 60))
    due_date: date | None = invoice_date + timedelta(days=rng.choice([15, 30, 30, 45, 60]))
    if rng.random() < 0.15:
        due_date = None

    profile.next_number += rng.randint(1, 7)
    number: str | None = f"{profile.prefix}{profile.next_number:05d}"

    template = {"fr": rng.choice(["classic", "compact"]), "en": rng.choice(["modern", "compact"])}[
        language
    ]
    date_style: Any
    if template == "compact":
        date_style = "iso"
    elif language == "fr":
        date_style = "fr_numeric"
    else:
        date_style = "en_long"

    vendor = Party(**asdict(profile.party))
    purchase_order = f"PO-{rng.randint(10000, 99999)}" if rng.random() < 0.4 else None

    inv = SynthInvoice(
        id=f"inv-{index:04d}",
        language=language,
        country=country,
        template=template,
        date_style=date_style,
        invoice_number=number,
        invoice_date=invoice_date,
        due_date=due_date,
        currency=currency,
        vendor=vendor,
        customer=make_customer(rng, country),
        lines=lines,
        subtotal=subtotal,
        tax_rate=rate,
        tax_amount=tax,
        total=total,
        purchase_order=purchase_order,
    )
    for anomaly in anomalies:
        if plant(inv, anomaly, rng, issued, ref_date):
            break
    return inv


def plant(
    inv: SynthInvoice,
    anomaly: str,
    rng: random.Random,
    issued: list[SynthInvoice],
    ref_date: date,
) -> bool:
    """Modifie la facture pour qu'elle porte l'anomalie ; False si inapplicable."""
    if anomaly == "total_mismatch":
        inv.total = money(inv.total + Decimal(rng.choice([1, 10, 100, -10])) + Decimal("0.5"))
    elif anomaly == "line_sum_mismatch":
        inv.lines[0].amount = money(inv.lines[0].amount + Decimal(rng.randint(5, 50)))
    elif anomaly == "missing_invoice_number":
        inv.invoice_number = None
    elif anomaly == "invalid_vat":
        if inv.vendor.vat_id is None:
            return False
        inv.vendor.vat_id = corrupt_until_invalid(inv.vendor.vat_id, rng, is_valid_vat)
    elif anomaly == "invalid_iban":
        if inv.vendor.iban is None:
            return False
        inv.vendor.iban = corrupt_until_invalid(inv.vendor.iban, rng, std_iban.is_valid)
    elif anomaly == "due_before_issue":
        inv.due_date = inv.invoice_date - timedelta(days=rng.randint(5, 30))
    elif anomaly == "ambiguous_date":
        if inv.language != "en":
            return False
        # Jour ≤ 12 pour que JJ/MM et MM/JJ soient tous deux plausibles.
        inv.invoice_date = inv.invoice_date.replace(day=rng.randint(1, 12))
        if inv.invoice_date.day == inv.invoice_date.month:
            inv.invoice_date = inv.invoice_date.replace(day=(inv.invoice_date.day % 12) + 1)
        if inv.invoice_date > ref_date:
            # Le jour tiré a placé la date dans le futur : on recule d'un mois (anomalie unique).
            month = inv.invoice_date.month - 1 or 12
            year = inv.invoice_date.year - (1 if month == 12 else 0)
            inv.invoice_date = inv.invoice_date.replace(year=year, month=month)
        inv.due_date = None
        inv.date_style = "gb_numeric" if inv.country == "GB" else "us_numeric"
        inv.template = "modern"
    elif anomaly == "duplicate":
        same_vendor = [o for o in issued if o.vendor == inv.vendor and o.invoice_number]
        if not same_vendor:
            return False
        inv.invoice_number = rng.choice(same_vendor).invoice_number
    else:
        raise ValueError(f"anomalie inconnue : {anomaly}")
    inv.anomalies.append(anomaly)
    return True
