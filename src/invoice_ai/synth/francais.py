"""Cas d'une facture française (GRILLE.md, A2), appliqués à une facture propre du générateur.

Toutes portent les mentions obligatoires et celles de la réforme : SIREN et SIRET du fournisseur,
RCS, pénalités de retard, escompte, indemnité de 40 €, SIREN du client, catégorie d'opération,
adresse de livraison (biens), option pour la TVA sur les débits (services). Chacune ajoute un cas
de `CASES` : plusieurs taux de TVA, avoir, facture d'acompte, facture de solde, remise globale.

Les anomalies restent plantées sur les factures simples. Les tirages viennent d'un générateur
aléatoire à part : sans l'option `french`, `generate` écrit les mêmes octets qu'avant.
"""

from __future__ import annotations

import copy
import random
import re
from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal

from faker import Faker
from stdnum import luhn

from invoice_ai.synth.model import Line, Party, SynthInvoice, VatLine, money

CASES = ("multi_taux", "avoir", "acompte", "solde", "remise")
RATES = (Decimal("20"), Decimal("10"), Decimal("5.5"), Decimal("2.1"))
GOODS = "livraison de biens"
CATEGORIES = ("prestations de services", GOODS, "livraison de biens et prestations de services")
VAT_ON_DEBITS = "Option pour le paiement de la TVA d'après les débits"


def siren_from(rng: random.Random) -> str:
    body = "".join(str(rng.randint(0, 9)) for _ in range(8))
    return body + luhn.calc_check_digit(body)


def with_company_ids(vendor: Party) -> Party:
    """SIREN tiré du n° de TVA, SIRET du siège et RCS : les mêmes sur toutes les factures d'un
    fournisseur."""
    assert vendor.vat_id is not None
    siren = vendor.vat_id[4:]
    city = re.sub(r"^\d{5} ", "", vendor.address.split(", ")[-1])
    return Party(
        name=vendor.name,
        address=vendor.address,
        vat_id=vendor.vat_id,
        iban=vendor.iban,
        siren=siren,
        siret=siren + "0001" + luhn.calc_check_digit(siren + "0001"),
        rcs=f"RCS {city} {siren[:3]} {siren[3:6]} {siren[6:]}",
    )


def french_invoice(
    source: SynthInvoice, n: int, rng: random.Random, issued: Iterable[SynthInvoice] = ()
) -> SynthInvoice:
    """Copie de `source` (facture française propre) avec toutes les mentions et le n-ième cas.
    `issued` : les factures déjà écrites du lot, pour ne pas en désigner une au hasard."""
    inv = copy.deepcopy(source)
    inv.document_type = "facture"
    inv.vendor = with_company_ids(inv.vendor)
    inv.customer.siren = siren_from(rng)
    inv.late_penalty = "trois fois le taux d'intérêt légal"
    inv.early_payment_discount = "néant"
    inv.recovery_fee = Decimal("40.00")
    inv.operation_category = CATEGORIES[n % len(CATEGORIES)]
    if inv.operation_category != CATEGORIES[0]:
        fake = Faker("fr_FR")
        fake.seed_instance(rng.randint(0, 10**9))
        inv.delivery_address = fake.address().replace("\n", ", ")
    if inv.operation_category != GOODS and n % 2 == 0:
        inv.vat_on_debits = VAT_ON_DEBITS
    case = CASES[n % len(CASES)]
    if case in ("avoir", "solde"):
        inv.refers_to = _earlier_number(inv, rng, issued)
    {
        "multi_taux": _several_rates,
        "avoir": _credit_note,
        "acompte": _deposit,
        "solde": _balance,
        "remise": _global_discount,
    }[case](inv, rng)
    return inv


def _earlier_number(inv: SynthInvoice, rng: random.Random, issued: Iterable[SynthInvoice]) -> str:
    """Numéro plus ancien que tous ceux du même fournisseur dans le lot : les suivants montent,
    donc aucune facture du lot ne porte ce numéro avec une autre date ou un autre type."""
    assert inv.invoice_number is not None
    prefix = inv.invoice_number[:-5]
    known = [o.invoice_number for o in (inv, *issued) if o.invoice_number]
    first = min(int(number[-5:]) for number in known if number[:-5] == prefix)
    return f"{prefix}{first - rng.randint(1, 60):05d}"


def _set_totals(inv: SynthInvoice, subtotal: Decimal) -> None:
    inv.subtotal = subtotal
    inv.tax_amount = money(subtotal * inv.tax_rate / 100)
    inv.total = inv.subtotal + inv.tax_amount


def _several_rates(inv: SynthInvoice, rng: random.Random) -> None:
    """Deux à trois taux légaux ; TVA de chaque taux = base × taux, total = somme des TVA."""
    if len(inv.lines) < 2:
        price = money(Decimal(rng.randint(500, 90000)) / 100)
        inv.lines.append(Line("Frais de déplacement", Decimal(1), price, price))
    rates = rng.sample(RATES, rng.choice([2, 3]))
    for k, line in enumerate(inv.lines):
        line.rate = rates[k % len(rates)]
    bases: dict[Decimal, Decimal] = {}
    for line in inv.lines:
        assert line.rate is not None
        bases[line.rate] = bases.get(line.rate, Decimal(0)) + line.amount
    inv.tax_breakdown = [
        VatLine(rate, base, money(base * rate / 100))
        for rate, base in sorted(bases.items(), reverse=True)
    ]
    inv.tax_rate = rates[0]
    inv.subtotal = sum(bases.values(), Decimal(0))
    inv.tax_amount = sum((x.amount for x in inv.tax_breakdown), Decimal(0))
    inv.total = inv.subtotal + inv.tax_amount


def _credit_note(inv: SynthInvoice, rng: random.Random) -> None:
    """Avoir sur une facture antérieure ; une fois sur deux, montants imprimés en négatif."""
    inv.document_type = "avoir"
    inv.refers_date = inv.invoice_date - timedelta(days=rng.randint(5, 40))
    inv.due_date = None
    inv.lines = inv.lines[:1]
    line = inv.lines[0]
    line.description = rng.choice(["Retour marchandise", "Geste commercial", "Erreur de quantité"])
    if rng.random() < 0.5:
        line.amount = -line.amount
    _set_totals(inv, line.amount)


def _deposit(inv: SynthInvoice, rng: random.Random) -> None:
    """Facture d'acompte : une ligne, et un net à payer égal au TTC."""
    inv.document_type = "acompte"
    share = rng.choice([30, 40, 50])
    amount = money(inv.subtotal * share / 100)
    quote = f"D-{inv.invoice_date.year}-{rng.randint(100, 999)}"
    inv.lines = [Line(f"Acompte de {share} % sur devis {quote}", Decimal(1), amount, amount)]
    _set_totals(inv, amount)
    inv.amount_due = inv.total


def _balance(inv: SynthInvoice, rng: random.Random) -> None:
    """Facture de solde : l'acompte déjà facturé se déduit du TTC."""
    inv.prepaid = money(inv.total * rng.choice([20, 30, 40]) / 100)
    inv.amount_due = inv.total - inv.prepaid


def _global_discount(inv: SynthInvoice, rng: random.Random) -> None:
    share = rng.choice([5, 10, 15])
    gross = inv.subtotal
    inv.discount = money(gross * share / 100)
    inv.discount_reason = f"Remise commerciale {share} %"
    _set_totals(inv, gross - inv.discount)
