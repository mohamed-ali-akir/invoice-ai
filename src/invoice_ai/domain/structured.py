"""Règles propres aux factures structurées (Factur-X, CII, UBL) : le XML fait foi, mais un PDF
Factur-X montre aussi un texte à l'œil. S'ils divergent sur ce qui sert à payer (IBAN, total,
n° de TVA du fournisseur), quelqu'un a pu modifier l'un sans l'autre : erreur et révision."""

from __future__ import annotations

import re
from decimal import Decimal

from invoice_ai.domain.models import Invoice, Issue
from invoice_ai.domain.normalize import compact_id, parse_amount

AMOUNT = re.compile(r"\d[\d   .,']*\d|\d")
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
    r"\bTTC\b|[àa] payer|net [àa] payer|total due|amount due|grand total|balance due", re.I
)


def _visible_totals(text: str) -> set[Decimal]:
    """Montants des lignes qui annoncent le total à payer ; à défaut d'une telle ligne, tous les
    montants de la page (un total HT égal par hasard ne doit pas couvrir un TTC modifié)."""
    labelled = [line for line in text.splitlines() if TOTAL_LABEL.search(line)]
    if not labelled:
        return visible_amounts(text)
    return set().union(*(visible_amounts(line) for line in labelled))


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
    if invoice.total is not None and invoice.total not in _visible_totals(visible_text):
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
