"""Extraction « oracle » : la `RawInvoice` qu'un LLM parfait recopierait depuis le document.

Les chaînes sont produites par les mêmes fonctions de formatage que le rendu PDF, donc identiques
à ce qui est imprimé. Sert à tester le domaine (normalisation + règles) sans LLM, et d'extracteur
factice pour les tests du pipeline.
"""

from __future__ import annotations

from invoice_ai.domain.models import RawInvoice, RawLineItem, RawParty
from invoice_ai.synth.model import Party, SynthInvoice
from invoice_ai.synth.render import fmt_amount, fmt_date, fmt_qty, fmt_rate

# Mapping anomalie plantée → code de problème que le domaine doit lever.
EXPECTED_ISSUE = {
    "total_mismatch": "total_mismatch",
    "line_sum_mismatch": "line_sum_mismatch",
    "missing_invoice_number": "missing_field",
    "invalid_vat": "invalid_vat",
    "invalid_iban": "invalid_iban",
    "due_before_issue": "due_before_issue",
    "ambiguous_date": "ambiguous_date",
    "duplicate": "duplicate",
}


def _party(party: Party) -> RawParty:
    return RawParty(name=party.name, address=party.address, vat_id=party.vat_id, iban=party.iban)


def oracle_raw(inv: SynthInvoice) -> RawInvoice:
    style = inv.date_style
    return RawInvoice(
        language=inv.language,
        invoice_number=inv.invoice_number,
        invoice_date=fmt_date(inv.invoice_date, style),
        due_date=fmt_date(inv.due_date, style) if inv.due_date else None,
        currency=None,
        vendor=_party(inv.vendor),
        customer=RawParty(name=inv.customer.name, address=inv.customer.address),
        subtotal=fmt_amount(inv.subtotal, inv),
        tax_rate=f"{fmt_rate(inv.tax_rate, inv)} %",
        tax_amount=fmt_amount(inv.tax_amount, inv),
        total=fmt_amount(inv.total, inv),
        purchase_order=inv.purchase_order,
        line_items=[
            RawLineItem(
                description=line.description,
                quantity=fmt_qty(line.quantity),
                unit_price=fmt_amount(line.unit_price, inv),
                amount=fmt_amount(line.amount, inv),
            )
            for line in inv.lines
        ],
    )
