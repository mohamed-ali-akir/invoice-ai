"""Erreurs qu'un LLM peut commettre avec des valeurs qui figurent bien sur le document :
champs intervertis, devise fausse. Chacune doit envoyer la facture en révision."""

import json
import random
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from invoice_ai.domain.rules import RuleContext
from invoice_ai.pipeline import process_document
from invoice_ai.synth.model import SynthInvoice, build_invoice, make_vendor_pool
from invoice_ai.synth.raw import oracle_raw
from invoice_ai.synth.render import fmt_amount, fmt_date, render_pdf
from tests.helpers import OracleExtractor, text_layer

REF = date(2026, 6, 15)
CTX = RuleContext(today=REF)


def clean_invoices(tmp_path: Path, country: str, n: int = 4) -> list[tuple[SynthInvoice, Path]]:
    rng = random.Random(8)
    pool = [p for p in make_vendor_pool(rng) if p.country == country]
    out = []
    for i in range(n):
        inv = build_invoice(i, rng, pool, [], REF, [])
        inv.due_date = inv.due_date or inv.invoice_date.replace(day=28)
        inv.purchase_order = f"PO-{40000 + i}"
        path = tmp_path / f"{country}-{i}.pdf"
        render_pdf(inv, path)
        path.with_suffix(".truth.json").write_text(json.dumps(inv.truth()), encoding="utf-8")
        out.append((inv, path))
    return out


def run(path: Path, **tamper: Any) -> set[str]:
    extractor = OracleExtractor(tamper=dict(tamper))
    result = process_document(path, loader=text_layer, extractor=extractor, context=CTX)
    assert result.status == ("needs_review" if tamper else "approved"), result.issues
    return {i.code for i in result.issues if i.severity != "info"}


@pytest.mark.parametrize("country", ["FR", "GB", "US"])
def test_untampered_invoices_are_approved(tmp_path: Path, country: str) -> None:
    for _, path in clean_invoices(tmp_path, country):
        assert run(path) == set()


@pytest.mark.parametrize("country", ["FR", "GB", "US"])
def test_swapped_fields_are_flagged(tmp_path: Path, country: str) -> None:
    for inv, path in clean_invoices(tmp_path, country):
        raw = oracle_raw(inv)
        assert "label_mismatch" in run(path, invoice_number=inv.purchase_order)
        assert inv.due_date is not None
        due = fmt_date(inv.due_date, inv.date_style)
        assert "label_mismatch" in run(path, invoice_date=due)
        if inv.tax_amount:  # à 0 % de taxe, total et sous-total sont réellement égaux
            assert run(path, total=raw.subtotal) & {"label_mismatch", "total_mismatch"}
            assert "label_mismatch" in run(path, subtotal=fmt_amount(inv.total, inv))
        customer_as_vendor = raw.vendor.model_copy(update={"name": inv.customer.name})
        assert run(path, vendor=customer_as_vendor) & {"same_party", "vendor_in_customer_block"}


def test_wrong_currency_is_flagged(tmp_path: Path) -> None:
    for _, path in clean_invoices(tmp_path, "US"):
        assert "currency_not_grounded" in run(path, currency="GBP")
