"""Règles propres aux factures structurées (Factur-X, CII, UBL) : le XML fait foi, mais un PDF
Factur-X montre aussi un texte à l'œil. S'ils divergent sur ce qui sert à payer (IBAN, total,
n° de TVA du fournisseur), quelqu'un a pu modifier l'un sans l'autre : erreur et révision."""

from __future__ import annotations

import re
from decimal import Decimal

from invoice_ai.domain.models import Invoice, Issue
from invoice_ai.domain.normalize import compact_id, parse_amount

AMOUNT = re.compile(r"(?<![\d/.,])\d{1,3}(?:[ \u00a0\u202f.,']?\d{3})*[.,]\d{2}(?![\d/])")
"""Un montant écrit avec ses centimes. Une date (14/02/2026), un code postal ou un numéro n'en sont
pas : sans cette exigence, « 75002 Paris » couvrait un total falsifié de 75 002,00."""
CREDIT_NOTE_CODES = frozenset({"381", "396", "532"})


def visible_amounts(text: str) -> set[Decimal]:
    found: set[Decimal] = set()
    for match in AMOUNT.finditer(text):
        for language in ("fr", "en"):
            parsed = parse_amount(match.group(0), language)
            if parsed.value is not None:
                found.add(parsed.value)
    return found


TOTAL_LABEL = re.compile(
    r"\bTTC\b|[àa] payer|total due|amount due|grand total|balance due|\btotal\b", re.I
)
NOT_THE_TOTAL = re.compile(r"\bHT\b|hors tax|sous-total|subtotal|\bTVA\b|\bVAT\b|\btax\b", re.I)


def _visible_totals(text: str) -> set[Decimal] | None:
    """Montants des lignes qui annoncent le total à payer (pas le HT ni la TVA). None : aucune
    ligne de total sur la page, le total du XML ne peut pas être vérifié."""
    lines = [
        line
        for line in text.splitlines()
        if TOTAL_LABEL.search(line)
        and not (NOT_THE_TOTAL.search(line) and not re.search(r"\bTTC\b", line, re.I))
    ]
    if not lines:
        return None
    return set().union(*(visible_amounts(line) for line in lines))


def xml_visible_issues(invoice: Invoice, visible_text: str) -> list[Issue]:
    """Écarts entre le XML et le texte visible du PDF qui le porte."""
    if not visible_text.strip():
        return [
            Issue(
                code="xml_visible_unreadable",
                field=None,
                severity="warning",
                message="texte visible du PDF illisible : impossible de le comparer au XML",
            )
        ]
    compact_text = re.sub(r"[^A-Za-z0-9]", "", visible_text).upper()
    issues: list[Issue] = []
    for path, value in (
        ("vendor.iban", invoice.vendor.iban),
        ("vendor.vat_id", invoice.vendor.vat_id),
    ):
        wanted = compact_id(value)
        if wanted and wanted not in compact_text:
            issues.append(
                Issue(
                    code="xml_visible_mismatch",
                    field=path,
                    severity="error",
                    message=f"{path} du XML absent du texte visible du PDF",
                )
            )
    totals = _visible_totals(visible_text)
    if invoice.total is not None and totals is None:
        issues.append(
            Issue(
                code="xml_visible_total_unlabelled",
                field="total",
                severity="warning",
                message="aucune ligne « Total TTC » ou « à payer » lisible : total du XML non vérifié",
            )
        )
    elif invoice.total is not None and totals is not None and invoice.total not in totals:
        issues.append(
            Issue(
                code="xml_visible_mismatch",
                field="total",
                severity="error",
                message="total du XML absent du texte visible du PDF",
            )
        )
    return issues


def document_type_issues(type_code: str | None) -> list[Issue]:
    """Un avoir lu comme une facture inverserait l'écriture : un humain confirme."""
    if type_code in CREDIT_NOTE_CODES:
        return [
            Issue(
                code="credit_note",
                field=None,
                severity="warning",
                message=f"avoir (type {type_code}) : montant à déduire, à confirmer",
            )
        ]
    return []
