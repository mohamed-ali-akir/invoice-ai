"""Extraction « oracle » : la `RawInvoice` qu'un LLM parfait recopierait depuis le document.

Les chaînes sont produites par les mêmes fonctions de formatage que le rendu PDF, donc identiques
à ce qui est imprimé. Sert à tester le domaine (normalisation + règles) sans LLM, et d'extracteur
factice pour les tests du pipeline.
"""

from __future__ import annotations

from decimal import Decimal

from invoice_ai.domain.models import RawInvoice, RawLineItem, RawParty, RawVatLine
from invoice_ai.synth.model import Party, SynthInvoice
from invoice_ai.synth.render import (
    fmt_amount,
    fmt_company_id,
    fmt_date,
    fmt_qty,
    fmt_rate,
    title_text,
)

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
    return RawParty(
        name=party.name,
        address=party.address,
        vat_id=party.vat_id,
        iban=party.iban,
        siren=fmt_company_id(party.siren) if party.siren else None,
        siret=fmt_company_id(party.siret) if party.siret else None,
        rcs=party.rcs,
    )


def oracle_raw(inv: SynthInvoice) -> RawInvoice:
    style = inv.date_style

    def optional(value: Decimal | None) -> str | None:
        return fmt_amount(value, inv) if value is not None else None

    return RawInvoice(
        language=inv.language,
        document_type=title_text(inv) if inv.document_type else None,
        invoice_number=inv.invoice_number,
        refers_to=inv.refers_to,
        invoice_date=fmt_date(inv.invoice_date, style),
        due_date=fmt_date(inv.due_date, style) if inv.due_date else None,
        currency=None,
        vendor=_party(inv.vendor),
        customer=_party(inv.customer),
        subtotal=fmt_amount(inv.subtotal, inv),
        # Plusieurs taux : aucun taux unique n'est imprimé.
        tax_rate=None if inv.tax_breakdown else f"{fmt_rate(inv.tax_rate, inv)} %",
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
        vat_breakdown=[
            RawVatLine(
                base=fmt_amount(x.base, inv),
                rate=f"{fmt_rate(x.rate, inv)} %",
                amount=fmt_amount(x.amount, inv),
            )
            for x in inv.tax_breakdown
        ],
        discount=optional(-inv.discount if inv.discount is not None else None),
        discount_reason=inv.discount_reason,
        prepaid=optional(-inv.prepaid if inv.prepaid is not None else None),
        amount_due=optional(inv.amount_due),
        late_penalty=inv.late_penalty,
        early_payment_discount=inv.early_payment_discount,
        recovery_fee=optional(inv.recovery_fee),
        delivery_address=inv.delivery_address,
        operation_category=inv.operation_category,
        vat_on_debits=inv.vat_on_debits,
    )
