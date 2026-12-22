"""Erreurs du modèle simulées sur les lignes des PDF du lot (`scripts/lot_grille.py`), sans Ollama.

Lecture parfaite de chaque facture propre, puis une erreur plantée sur une ligne. Quantité collée
au prix ou prix d'une autre ligne : la rangée imprimée suffit à réparer. Montants permutés ou
répétés : jamais de facture qui passe avec une ligne fausse.
"""

from __future__ import annotations

import collections
import itertools
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.grounding import drop_unwritten_line_adjustments, unit_price_from_row
from invoice_ai.domain.models import RawInvoice
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import RuleContext, validate
from invoice_ai.ocr import load_document
from tests.test_lot_grille import lot

SEED = 601
SHEETS = 10
Case = tuple[dict[str, Any], RawInvoice, OcrDocument]


@pytest.fixture(scope="module")
def cases(tmp_path_factory: pytest.TempPathFactory) -> list[Case]:
    folder: Path = tmp_path_factory.mktemp("lignes")
    found: list[Case] = []
    for doc, scan in lot.planned(SEED, 60):
        if scan or doc.anomalies or doc.kind != "facture" or len(found) == SHEETS:
            continue
        lot.render(doc, folder / f"{doc.id}.pdf")
        truth = lot.truth_of(doc, SEED, lot.ref_for(SEED))
        found.append((truth, lot.oracle_raw(truth), load_document(folder / f"{doc.id}.pdf")))
    repeated = [
        t for t, _, _ in found if len({x["description"] for x in t["lines"]}) < len(t["lines"])
    ]
    assert len(found) == SHEETS and repeated  # des désignations en double : le cas mesuré
    return found


def edit(raw: RawInvoice, changes: dict[int, dict[str, str | None]]) -> RawInvoice:
    lines = [x.model_copy(update=changes.get(k, {})) for k, x in enumerate(raw.line_items)]
    return raw.model_copy(update={"line_items": lines})


def glued(raw: RawInvoice) -> Iterator[RawInvoice]:
    for k, line in enumerate(raw.line_items):
        units = (line.unit_price or "").split(",")[0]
        if units.isdigit() and len(units) == 3 and line.quantity != "1":
            yield edit(
                raw, {k: {"quantity": "1", "unit_price": f"{line.quantity} {line.unit_price}"}}
            )


def price_of_another_line(raw: RawInvoice) -> Iterator[RawInvoice]:
    prices = [x.unit_price for x in raw.line_items]
    for k, price in enumerate(prices):
        other = prices[(k + 1) % len(prices)]
        if other != price:
            yield edit(raw, {k: {"unit_price": other}})


def swapped_amounts(raw: RawInvoice) -> Iterator[RawInvoice]:
    amounts = [x.amount for x in raw.line_items]
    for j in range(len(amounts)):
        for k in range(j + 1, len(amounts)):
            if amounts[j] != amounts[k]:
                yield edit(raw, {j: {"amount": amounts[k]}, k: {"amount": amounts[j]}})


def repeated_description(raw: RawInvoice) -> Iterator[RawInvoice]:
    """Une ligne au nom d'une autre, et une quantité collée quelque part."""
    names = [x.description for x in raw.line_items]
    for k, name in enumerate(names):
        for other in sorted({n or "" for n in names} - {name or ""}):
            yield from glued(edit(raw, {k: {"description": other}}))


def outcomes(
    cases: list[Case], error: Callable[[RawInvoice], Iterator[RawInvoice]]
) -> dict[str, int]:
    seen: collections.Counter[str] = collections.Counter()
    for truth, raw, document in cases:
        wanted = [
            tuple(Decimal(x[key]) for key in ("quantity", "unit_price", "amount"))
            for x in truth["lines"]
        ]
        for bad in error(raw):
            read, _ = drop_unwritten_line_adjustments(bad, document)
            read, _ = unit_price_from_row(read, document)
            invoice = normalize(read).invoice
            codes = {
                i.code
                for i in validate(invoice, RuleContext(today=date.fromisoformat(truth["ref_date"])))
            }
            if codes & {"line_amount_mismatch", "line_sum_mismatch"}:
                seen["revision"] += 1
            else:
                got = [(x.quantity, x.unit_price, x.amount) for x in invoice.line_items]
                seen["juste" if got == wanted else "silencieuse"] += 1
    return dict(seen)


@pytest.mark.parametrize(("error", "in_review"), [(glued, 5), (price_of_another_line, 0)])
def test_misread_quantity_or_price_is_taken_back_from_the_row(
    cases: list[Case], error: Callable[[RawInvoice], Iterator[RawInvoice]], in_review: int
) -> None:
    """Valeurs collées sur une page dont les lignes ne portent pas de devise : « 3 625,97 » peut
    aussi être un tarif et une quantité, l'humain tranche entre lignes de même désignation."""
    seen = outcomes(cases, error)
    assert "silencieuse" not in seen and seen.get("revision", 0) <= in_review, seen
    assert seen["juste"] >= 25, seen


def test_swapped_amounts_never_pass(cases: list[Case]) -> None:
    seen = outcomes(cases, swapped_amounts)
    assert set(seen) == {"revision"} and seen["revision"] >= 20, seen


def test_a_line_under_another_name_never_gets_the_numbers_of_its_row(cases: list[Case]) -> None:
    tried = 0
    for _, raw, document in cases:
        names = [x.description for x in raw.line_items]
        for bad in itertools.islice(repeated_description(raw), 0, None, 3):
            tried += 1
            fixed, _ = unit_price_from_row(bad, document)
            for name, before, after in zip(names, bad.line_items, fixed.line_items, strict=True):
                assert after == before or after.description == name, (name, before, after)
    assert tried >= 150, tried
