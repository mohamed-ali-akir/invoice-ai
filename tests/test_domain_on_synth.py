"""Bout en bout du domaine : facture synthétique → extraction oracle → normalisation → règles.

Avec une extraction parfaite, le domaine doit approuver chaque facture propre et signaler
chaque anomalie plantée avec le bon code.
"""

import random
from datetime import date

import pytest

from invoice_ai.domain.decision import decide
from invoice_ai.domain.models import Invoice
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import RuleContext, validate
from invoice_ai.synth.francais import CASES, french_invoice
from invoice_ai.synth.model import ANOMALIES, SynthInvoice, build_invoice, make_vendor_pool
from invoice_ai.synth.raw import EXPECTED_ISSUE, oracle_raw

REF = date(2026, 6, 15)


def run_domain(inv: SynthInvoice, previous: list[SynthInvoice]) -> set[str]:
    seen = {(p.vendor.name, p.invoice_number) for p in previous}
    ctx = RuleContext(today=REF, is_duplicate=lambda v, n: (v, n) in seen)
    result = normalize(oracle_raw(inv))
    issues = result.issues + validate(result.invoice, ctx)
    decision = decide(issues)
    return {i.code for i in decision.reasons}


def test_clean_invoices_are_approved() -> None:
    rng = random.Random(1)
    pool = make_vendor_pool(rng)
    issued: list[SynthInvoice] = []
    for i in range(60):
        inv = build_invoice(i, rng, pool, issued, REF, [])
        assert run_domain(inv, issued) == set(), inv.truth()
        issued.append(inv)


def read_fields(inv: Invoice) -> dict[str, object]:
    return {
        "type": inv.document_type,
        "refers_to": inv.refers_to,
        "siren": (inv.vendor.siren, inv.vendor.siret, inv.customer.siren),
        "tva": [(v.rate, v.base, v.amount) for v in inv.vat_breakdown],
        "montants": (inv.discount, inv.prepaid, inv.amount_due, inv.recovery_fee),
        "mentions": (inv.vendor.rcs, inv.late_penalty, inv.early_payment_discount),
        "réforme": (inv.operation_category, inv.delivery_address, inv.vat_on_debits),
    }


def printed_fields(inv: SynthInvoice) -> dict[str, object]:
    types = {"facture": "invoice", "avoir": "credit_note", "acompte": "prepayment"}
    categories = {
        "prestations de services": "services",
        "livraison de biens": "goods",
        "livraison de biens et prestations de services": "mixed",
    }
    return {
        "type": types[inv.document_type or ""],
        "refers_to": inv.refers_to,
        "siren": (inv.vendor.siren, inv.vendor.siret, inv.customer.siren),
        "tva": [(v.rate, v.base, v.amount) for v in inv.tax_breakdown],
        "montants": (inv.discount, inv.prepaid, inv.amount_due, inv.recovery_fee),
        "mentions": (inv.vendor.rcs, inv.late_penalty, inv.early_payment_discount),
        "réforme": (
            categories[inv.operation_category or ""],
            inv.delivery_address,
            True if inv.vat_on_debits else None,
        ),
    }


@pytest.mark.grille("A2", "synth_nouveaux_cas")
def test_french_cases_are_read_whole_and_approved() -> None:
    """Chaque cas français : tous les champs imprimés arrivent dans la facture normalisée, et les
    règles approuvent (sauf l'avoir, toujours relu)."""
    rng, french_rng = random.Random(4), random.Random("francais")
    pool = [p for p in make_vendor_pool(rng) if p.country == "FR"]
    issued: list[SynthInvoice] = []
    for i in range(60):
        source = build_invoice(i, rng, pool, issued, REF, [])
        inv = french_invoice(source, i, french_rng)
        assert read_fields(normalize(oracle_raw(inv)).invoice) == printed_fields(inv)
        expected = {"credit_note"} if CASES[i % len(CASES)] == "avoir" else set()
        assert run_domain(inv, issued) == expected, inv.truth()
        issued.append(source)


@pytest.mark.parametrize("anomaly", ANOMALIES)
def test_each_planted_anomaly_is_flagged(anomaly: str) -> None:
    rng = random.Random(2)
    pool = make_vendor_pool(rng)
    issued: list[SynthInvoice] = []
    planted = 0
    for i in range(40):
        inv = build_invoice(i, rng, pool, issued, REF, [anomaly] if i >= 10 else [])
        reasons = run_domain(inv, issued)
        issued.append(inv)
        if inv.anomalies:
            planted += 1
            assert EXPECTED_ISSUE[anomaly] in reasons, (anomaly, reasons, inv.truth())
    assert planted > 0
