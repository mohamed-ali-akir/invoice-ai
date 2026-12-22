"""Dessine une facture synthétique en PDF (reportlab), avec plusieurs mises en page."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

from invoice_ai.synth.model import SynthInvoice

MONTHS_EN = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]
SYMBOLS = {"EUR": "€", "GBP": "£", "USD": "$"}


def fmt_date(value: date, style: str) -> str:
    if style == "fr_numeric":
        return value.strftime("%d/%m/%Y")
    if style == "en_long":
        return f"{MONTHS_EN[value.month - 1]} {value.day}, {value.year}"
    if style == "us_numeric":
        return value.strftime("%m/%d/%Y")
    if style == "gb_numeric":
        return value.strftime("%d/%m/%Y")
    return value.isoformat()


def fmt_amount(value: Decimal, inv: SynthInvoice) -> str:
    sign = "-" if value < 0 else ""
    units, cents = f"{abs(value):.2f}".split(".")
    if inv.template == "compact":
        return f"{sign}{units}.{cents} {inv.currency}"
    groups: list[str] = []
    while len(units) > 3:
        groups.insert(0, units[-3:])
        units = units[:-3]
    groups.insert(0, units)
    if inv.language == "fr":
        return f"{sign}{' '.join(groups)},{cents} €"
    return f"{sign}{SYMBOLS[inv.currency]}{','.join(groups)}.{cents}"


def plain(value: Decimal) -> str:
    """`Decimal('20')` → `'20'`, `Decimal('5.50')` → `'5.5'` (jamais de notation `2E+1`)."""
    return format(value.normalize(), "f")


def fmt_qty(value: Decimal) -> str:
    return plain(value)


def fmt_rate(value: Decimal, inv: SynthInvoice) -> str:
    text = plain(value)
    return text.replace(".", ",") if inv.language == "fr" else text


def fmt_company_id(value: str) -> str:
    """SIREN « 123 456 782 » ou SIRET « 123 456 782 00010 »."""
    return " ".join(filter(None, (value[:3], value[3:6], value[6:9], value[9:])))


LABELS = {
    "fr": {
        "title": "FACTURE",
        "number": "N° de facture",
        "date": "Date",
        "due": "Échéance",
        "client": "Facturé à",
        "po": "Bon de commande",
        "desc": "Désignation",
        "qty": "Qté",
        "unit": "Prix unitaire",
        "amount": "Montant HT",
        "subtotal": "Total HT",
        "tax": "TVA",
        "total": "Total TTC",
        "vat": "N° TVA",
        "iban": "IBAN",
    },
    "en": {
        "title": "INVOICE",
        "number": "Invoice #",
        "date": "Invoice date",
        "due": "Due date",
        "client": "Bill to",
        "po": "PO number",
        "desc": "Description",
        "qty": "Qty",
        "unit": "Unit price",
        "amount": "Amount",
        "subtotal": "Subtotal",
        "tax": "VAT",
        "total": "Total due",
        "vat": "VAT No",
        "iban": "IBAN",
    },
}


def render_pdf(inv: SynthInvoice, path: Path) -> None:
    canvas = Canvas(str(path), pagesize=A4)
    canvas.setTitle(f"Invoice {inv.invoice_number or ''}".strip())
    if inv.template == "compact":
        draw_compact(canvas, inv)
    else:
        draw_classic(canvas, inv, vendor_right=inv.template == "modern")
    canvas.showPage()
    canvas.save()


def title_text(inv: SynthInvoice) -> str:
    titles = {"avoir": "AVOIR", "acompte": "FACTURE D'ACOMPTE"}
    return titles.get(inv.document_type or "", LABELS[inv.language]["title"])


def number_label(inv: SynthInvoice) -> str:
    return "N° d'avoir" if inv.document_type == "avoir" else LABELS[inv.language]["number"]


def credited_invoice(inv: SynthInvoice) -> str | None:
    if inv.document_type != "avoir" or inv.refers_date is None:
        return None
    return f"{inv.refers_to} du {fmt_date(inv.refers_date, inv.date_style)}"


def customer_details(inv: SynthInvoice) -> list[str]:
    rows = []
    if inv.customer.siren:
        rows.append(f"SIREN : {fmt_company_id(inv.customer.siren)}")
    if inv.delivery_address:
        rows.append(f"Adresse de livraison : {inv.delivery_address}")
    return rows


def draw_mentions(canvas: Canvas, inv: SynthInvoice) -> None:
    """Mentions légales et mentions de la réforme, au-dessus du pied de page."""
    if inv.vendor.siret is None or inv.recovery_fee is None:
        return
    rows = [
        f"SIRET {fmt_company_id(inv.vendor.siret)} - {inv.vendor.rcs}",
        f"Pénalités de retard : {inv.late_penalty}. "
        f"Escompte pour paiement anticipé : {inv.early_payment_discount}.",
        f"Indemnité forfaitaire pour frais de recouvrement : {fmt_amount(inv.recovery_fee, inv)}",
        f"Catégorie de l'opération : {inv.operation_category}",
    ]
    if inv.vat_on_debits:
        rows.append(inv.vat_on_debits)
    canvas.setFont("Helvetica", 8)
    for k, row in enumerate(rows):
        canvas.drawString(50, 150 - 11 * k, row)


def tax_label(inv: SynthInvoice) -> str:
    base = "Sales tax" if inv.country == "US" else LABELS[inv.language]["tax"]
    return f"{base} {fmt_rate(inv.tax_rate, inv)} %"


def draw_party_block(canvas: Canvas, inv: SynthInvoice, x: float, y: float) -> None:
    lab = LABELS[inv.language]
    canvas.setFont("Helvetica-Bold", 13)
    canvas.drawString(x, y, inv.vendor.name)
    canvas.setFont("Helvetica", 9)
    yy = y - 14
    for part in inv.vendor.address.split(", "):
        canvas.drawString(x, yy, part)
        yy -= 11
    if inv.vendor.vat_id:
        canvas.drawString(x, yy, f"{lab['vat']} : {inv.vendor.vat_id}")


def draw_lines_table(canvas: Canvas, inv: SynthInvoice, y: float) -> float:
    lab = LABELS[inv.language]
    cols = [50, 300, 360, 460]
    rate_col = 425
    canvas.setFont("Helvetica-Bold", 10)
    for x, text in zip(cols, [lab["desc"], lab["qty"], lab["unit"], lab["amount"]], strict=True):
        canvas.drawString(x, y, text)
    if inv.tax_breakdown:
        canvas.drawString(rate_col, y, lab["tax"])
    canvas.line(50, y - 4, 545, y - 4)
    canvas.setFont("Helvetica", 10)
    y -= 20
    for line in inv.lines:
        canvas.drawString(cols[0], y, line.description)
        canvas.drawString(cols[1], y, fmt_qty(line.quantity))
        canvas.drawString(cols[2], y, fmt_amount(line.unit_price, inv))
        canvas.drawString(cols[3], y, fmt_amount(line.amount, inv))
        if line.rate is not None:
            canvas.drawString(rate_col, y, f"{fmt_rate(line.rate, inv)} %")
        y -= 18
    canvas.line(50, y + 8, 545, y + 8)
    return y


def draw_totals(canvas: Canvas, inv: SynthInvoice, y: float) -> float:
    lab = LABELS[inv.language]
    rows = [
        (lab["subtotal"], inv.subtotal, False),
        (tax_label(inv), inv.tax_amount, False),
        (lab["total"], inv.total, True),
    ]
    if inv.tax_breakdown:
        rows[1:2] = [
            (f"TVA {fmt_rate(x.rate, inv)} % sur {fmt_amount(x.base, inv)}", x.amount, False)
            for x in inv.tax_breakdown
        ] + [("Total TVA", inv.tax_amount, False)]
    if inv.discount is not None:
        rows.insert(0, (inv.discount_reason or "", -inv.discount, False))
    if inv.prepaid is not None:
        rows.append((f"Acompte versé (facture {inv.refers_to})", -inv.prepaid, False))
    if inv.amount_due is not None:
        rows.append(("Net à payer", inv.amount_due, True))
    for label, value, bold in rows:
        canvas.setFont("Helvetica-Bold" if bold else "Helvetica", 11 if bold else 10)
        canvas.drawString(260 if inv.document_type else 340, y, label)
        canvas.drawRightString(545, y, fmt_amount(value, inv))
        y -= 18
    return y


def draw_classic(canvas: Canvas, inv: SynthInvoice, vendor_right: bool) -> None:
    lab = LABELS[inv.language]
    top = 800.0
    vendor_x, meta_x = (330.0, 50.0) if vendor_right else (50.0, 330.0)
    draw_party_block(canvas, inv, vendor_x, top)

    canvas.setFont("Helvetica-Bold", 22)
    canvas.drawString(meta_x, top - 5, title_text(inv))
    canvas.setFont("Helvetica", 10)
    yy = top - 30
    meta = []
    if inv.invoice_number:
        meta.append((number_label(inv), inv.invoice_number))
    meta.append((lab["date"], fmt_date(inv.invoice_date, inv.date_style)))
    if inv.due_date:
        meta.append((lab["due"], fmt_date(inv.due_date, inv.date_style)))
    if inv.purchase_order:
        meta.append((lab["po"], inv.purchase_order))
    if credited := credited_invoice(inv):
        meta.append(("Avoir sur facture", credited))
    for label, value in meta:
        canvas.drawString(meta_x, yy, f"{label} : {value}")
        yy -= 14

    canvas.setFont("Helvetica-Bold", 10)
    canvas.drawString(50, 660, lab["client"])
    canvas.setFont("Helvetica", 10)
    canvas.drawString(50, 646, inv.customer.name)
    canvas.drawString(50, 633, inv.customer.address)
    for k, row in enumerate(customer_details(inv)):
        canvas.drawString(50, 620 - 13 * k, row)

    y = draw_lines_table(canvas, inv, 590)
    y = draw_totals(canvas, inv, y - 20)
    draw_mentions(canvas, inv)
    if inv.vendor.iban:
        canvas.setFont("Helvetica", 9)
        canvas.drawString(50, 80, f"{lab['iban']} : {inv.vendor.iban}")


def draw_compact(canvas: Canvas, inv: SynthInvoice) -> None:
    lab = LABELS[inv.language]
    canvas.setFillGray(0.92)
    canvas.rect(40, 770, 515, 50, stroke=0, fill=1)
    canvas.setFillGray(0)
    canvas.setFont("Helvetica-Bold", 16)
    canvas.drawString(50, 795, inv.vendor.name)
    canvas.setFont("Helvetica", 9)
    canvas.drawString(50, 780, inv.vendor.address)

    canvas.setFont("Helvetica-Bold", 12)
    canvas.drawString(50, 740, title_text(inv))
    canvas.setFont("Helvetica", 10)
    meta = []
    if inv.invoice_number:
        meta.append((number_label(inv), inv.invoice_number))
    meta.append((lab["date"], fmt_date(inv.invoice_date, inv.date_style)))
    if inv.due_date:
        meta.append((lab["due"], fmt_date(inv.due_date, inv.date_style)))
    if inv.purchase_order:
        meta.append((lab["po"], inv.purchase_order))
    x = 50.0
    for label, value in meta:
        canvas.drawString(x, 722, f"{label}: {value}")
        x += 130
    if credited := credited_invoice(inv):
        canvas.drawString(50, 708, f"Avoir sur facture: {credited}")

    canvas.drawString(50, 695, f"{lab['client']}: {inv.customer.name} - {inv.customer.address}")
    if details := customer_details(inv):
        canvas.drawString(50, 682, "   ".join(details))

    y = draw_lines_table(canvas, inv, 660)
    y = draw_totals(canvas, inv, y - 20)
    draw_mentions(canvas, inv)
    canvas.setFont("Helvetica", 8)
    footer = []
    if inv.vendor.vat_id:
        footer.append(f"{lab['vat']}: {inv.vendor.vat_id}")
    if inv.vendor.iban:
        footer.append(f"{lab['iban']}: {inv.vendor.iban}")
    canvas.drawString(50, 60, "   |   ".join(footer))
