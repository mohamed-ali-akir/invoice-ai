"""Bout en bout du domaine : facture synthétique → extraction oracle → normalisation → règles.

Avec une extraction parfaite, le domaine doit approuver chaque facture propre et signaler
chaque anomalie plantée avec le bon code.
"""

import random
from datetime import date

import pytest

from invoice_ai.domain.decision import decide
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import RuleContext, validate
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
