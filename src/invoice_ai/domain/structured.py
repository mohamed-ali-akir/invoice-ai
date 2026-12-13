"""Règles propres aux factures structurées (Factur-X, CII, UBL) : le XML fait foi, mais un PDF
Factur-X montre aussi un texte à l'œil. S'ils divergent sur ce qui sert à payer (IBAN, total,
n° de TVA du fournisseur), quelqu'un a pu modifier l'un sans l'autre : erreur et révision."""

from __future__ import annotations

import re
from decimal import Decimal

from invoice_ai.domain.models import DocumentType, Invoice, Issue
from invoice_ai.domain.normalize import compact_id, parse_amount

AMOUNT = re.compile(r"(?<![\d/.,])\d{1,3}(?:[ \u00a0\u202f.,']?\d{3})*[.,]\d{2}(?![\d/])")
"""Un montant écrit avec ses centimes. Une date (14/02/2026), un code postal ou un numéro n'en sont
pas : sans cette exigence, « 75002 Paris » couvrait un total falsifié de 75 002,00."""
DOCUMENT_TYPES: dict[str, DocumentType] = {
    "380": "invoice",
    "384": "invoice",
    "389": "invoice",
    "751": "invoice",
    "393": "invoice",
    "501": "invoice",
    "471": "invoice",
    "472": "invoice",
    "473": "invoice",
    "381": "credit_note",
    "261": "credit_note",
    "262": "credit_note",
    "396": "credit_note",
    "502": "credit_note",
    "503": "prepayment_credit",
    "532": "credit_note",
    "386": "prepayment",
    "500": "prepayment",
}
"""UNTDID 1001 et liste de la réforme française : facture, facture rectificative, autofacture,
facture affacturée (393, 501) et rectificative affacturée (471 à 473) ; avoir, avoir de remise
globale, avoir d'acompte ; facture et autofacture d'acompte."""

CORRECTIVE_TYPES = frozenset({"384", "471", "472", "473"})
"""Facture rectificative : sans la facture d'origine (BT-25), la charge serait comptée deux fois."""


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
INCLUDES_TAX = re.compile(
    r"\bTTC\b|TVA\s+(?:incluse|comprise)|incl(?:\.|uding|usive|uded)?\s+(?:of\s+)?(?:VAT|tax)",
    re.I,
)
"""« Total TTC », « Montant total TVA incluse », « Total incl. VAT » : le total à payer."""


def _visible_totals(text: str) -> set[Decimal] | None:
    """Montants des lignes qui annoncent le total à payer (pas le HT ni la TVA). None : aucune
    ligne de total sur la page, le total du XML ne peut pas être vérifié."""
    all_lines = text.splitlines()
    found: list[set[Decimal]] = []
    for n, line in enumerate(all_lines):
        if not TOTAL_LABEL.search(line) or (
            NOT_THE_TOTAL.search(line) and not INCLUDES_TAX.search(line)
        ):
            continue
        amounts = visible_amounts(line)
        if not amounts and n + 1 < len(all_lines):
            amounts = visible_amounts(all_lines[n + 1])  # totaux en tableau : montants dessous
        found.append(amounts)
    if not found:
        return None
    return set().union(*found)


def _rib_visible(path: str, iban: str, text: str) -> bool:
    """IBAN français affiché en RIB (« Banque 30006 Guichet 00001 Compte … Clé 89 ») : ses
    chiffres, sans le « FR76 », se suivent dans les chiffres du texte visible."""
    if path != "vendor.iban" or not iban.startswith("FR"):
        return False
    bban = re.sub(r"\D", "", iban[4:])
    return len(bban) >= 15 and bban in re.sub(r"\D", "", text)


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
        if wanted and wanted not in compact_text and not _rib_visible(path, wanted, visible_text):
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


def document_type_issues(type_code: str | None, invoice: Invoice | None = None) -> list[Issue]:
    """Un code de type inconnu n'est pas traité en silence comme une facture : un humain dit ce
    qu'est le document (pro forma, avoir d'un type rare…). Une rectificative sans facture
    d'origine part en révision ; avec elle, la règle des références s'en charge."""
    if type_code in CORRECTIVE_TYPES and not (invoice and invoice.refers_to):
        return [
            Issue(
                code="correction_unread",
                field="refers_to",
                severity="warning",
                message=f"facture rectificative (type {type_code}) sans facture d'origine : "
                "la charge risque d'être comptée deux fois",
            )
        ]
    if type_code in DOCUMENT_TYPES:
        return []
    return [
        Issue(
            code="unknown_document_type",
            field=None,
            severity="warning",
            message=f"type de document {type_code or 'absent'} inconnu : à préciser",
        )
    ]
