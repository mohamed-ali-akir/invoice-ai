"""Sonde hors distribution : factures françaises propres dessinées avec 3 gabarits que le
générateur du projet ne connaît pas (libellés réalistes, mentions légales, multi-page).

Usage : python scripts/probes/ood_templates.py <dossier_sortie> [n], puis invoice-ai eval <dossier>
"""

from __future__ import annotations

import json
import random
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

from invoice_ai.synth.degrade import degrade
from invoice_ai.synth.model import Line, SynthInvoice, build_invoice, make_vendor_pool, money
from invoice_ai.synth.render import fmt_date, plain

REF = date(2026, 12, 9)


def eur(value: Decimal) -> str:
    units, cents = f"{abs(value):.2f}".split(".")
    groups = []
    while len(units) > 3:
        groups.insert(0, units[-3:])
        units = units[:-3]
    groups.insert(0, units)
    return f"{'-' if value < 0 else ''}{'.'.join(groups)},{cents} EUR"


def legal_footer(c: Canvas, inv: SynthInvoice, rng: random.Random) -> None:
    siren = f"{rng.randint(100, 999)} {rng.randint(100, 999)} {rng.randint(100, 999)}"
    c.setFont("Helvetica", 7)
    c.drawString(
        40,
        60,
        f"{inv.vendor.name} - SAS au capital de 10 000 EUR - RCS Lyon {siren} - "
        f"SIRET {siren.replace(' ', '')}00027",
    )
    c.drawString(
        40,
        50,
        "Pénalités de retard : 3 fois le taux d'intérêt légal. Indemnité forfaitaire "
        "pour frais de recouvrement : 40,00 EUR. Escompte pour paiement anticipé : néant.",
    )
    c.drawString(40, 40, f"TVA intracommunautaire : {inv.vendor.vat_id or '-'}")


def bank_block(c: Canvas, inv: SynthInvoice, x: float, y: float) -> None:
    if not inv.vendor.iban:
        return
    c.setFont("Helvetica-Bold", 8)
    c.drawString(x, y, "Coordonnées bancaires")
    c.setFont("Helvetica", 8)
    c.drawString(x, y - 11, f"IBAN {inv.vendor.iban}")
    c.drawString(x, y - 22, "BIC AGRIFRPP869")


def table(c: Canvas, inv: SynthInvoice, y: float, lines: list[Line]) -> float:
    c.setFont("Helvetica-Bold", 8)
    for x, t in (
        (40, "Réf."),
        (80, "Libellé"),
        (330, "Quantité"),
        (390, "PU HT"),
        (470, "Total HT"),
    ):
        c.drawString(x, y, t)
    c.setFont("Helvetica", 8)
    y -= 14
    for i, line in enumerate(lines, 1):
        c.drawString(40, y, f"A{i:03d}")
        c.drawString(80, y, line.description)
        c.drawRightString(370, y, plain(line.quantity).replace(".", ","))
        c.drawRightString(450, y, eur(line.unit_price))
        c.drawRightString(555, y, eur(line.amount))
        y -= 12
    return y


def totals_box(c: Canvas, inv: SynthInvoice, y: float) -> None:
    c.rect(360, y - 52, 195, 62)
    rows = [
        ("Montant HT", inv.subtotal),
        (f"TVA ({plain(inv.tax_rate).replace('.', ',')} %)", inv.tax_amount),
        ("Net à payer", inv.total),
    ]
    for label, value in rows:
        c.setFont("Helvetica-Bold" if label == "Net à payer" else "Helvetica", 9)
        c.drawString(368, y, label)
        c.drawRightString(550, y, eur(value))
        y -= 18


def tpl_entete(c: Canvas, inv: SynthInvoice, rng: random.Random) -> None:
    """Gabarit A : en-tête bandeau, méta en tableau libellé-dessus-valeur, client à droite."""
    c.setFont("Helvetica-Bold", 15)
    c.drawString(40, 800, inv.vendor.name.upper())
    c.setFont("Helvetica", 8)
    c.drawString(40, 788, inv.vendor.address)
    c.setFont("Helvetica", 9)
    c.drawString(330, 760, "Adressé à :")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(330, 748, inv.customer.name)
    c.setFont("Helvetica", 8)
    c.drawString(330, 737, inv.customer.address)
    c.drawString(
        330,
        726,
        f"SIREN client : {rng.randint(100, 999)} {rng.randint(100, 999)} {rng.randint(100, 999)}",
    )
    c.setFont("Helvetica-Bold", 13)
    c.drawString(40, 700, "Facture")
    heads = ["Facture n°", "Date d'émission", "Date d'échéance", "Votre commande"]
    vals = [
        inv.invoice_number or "",
        fmt_date(inv.invoice_date, inv.date_style),
        fmt_date(inv.due_date, inv.date_style) if inv.due_date else "",
        inv.purchase_order or "",
    ]
    for i, (h, v) in enumerate(zip(heads, vals, strict=True)):
        c.setFont("Helvetica", 7)
        c.drawString(40 + i * 125, 680, h)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(40 + i * 125, 668, v)
    y = table(c, inv, 630, inv.lines)
    totals_box(c, inv, y - 30)
    c.setFont("Helvetica", 8)
    c.drawString(40, y - 30, "Conditions de paiement : 30 jours fin de mois, par virement.")
    bank_block(c, inv, 40, 130)
    legal_footer(c, inv, rng)


def tpl_colonnes(c: Canvas, inv: SynthInvoice, rng: random.Random) -> None:
    """Gabarit B : deux colonnes, fournisseur à droite, montants en toutes lettres en plus."""
    c.setFont("Helvetica-Bold", 11)
    c.drawString(330, 805, inv.vendor.name)
    c.setFont("Helvetica", 8)
    for i, part in enumerate(inv.vendor.address.split(", ")):
        c.drawString(330, 793 - i * 10, part)
    c.drawString(330, 763, f"N° TVA : {inv.vendor.vat_id or '-'}")
    c.setFont("Helvetica-Bold", 18)
    c.drawString(40, 800, "FACTURE")
    c.setFont("Helvetica", 9)
    c.drawString(40, 780, f"Numéro : {inv.invoice_number or ''}")
    c.drawString(40, 768, f"Le {fmt_date(inv.invoice_date, inv.date_style)}")
    if inv.due_date:
        c.drawString(40, 756, f"À régler avant le {fmt_date(inv.due_date, inv.date_style)}")
    c.drawString(40, 720, "Client")
    c.drawString(40, 708, f"{inv.customer.name}, {inv.customer.address}")
    if inv.purchase_order:
        c.drawString(40, 696, f"Réf. commande client : {inv.purchase_order}")
    y = table(c, inv, 660, inv.lines)
    totals_box(c, inv, y - 30)
    c.setFont("Helvetica-Oblique", 8)
    c.drawString(
        40,
        y - 110,
        "Arrêtée la présente facture à la somme indiquée ci-dessus, toutes taxes comprises.",
    )
    bank_block(c, inv, 360, 130)
    legal_footer(c, inv, rng)


def tpl_multipage(c: Canvas, inv: SynthInvoice, rng: random.Random) -> None:
    """Gabarit C : lignes répétées sur deux pages, totaux en page 2."""
    tpl_header_small(c, inv, page=1)
    first = inv.lines * 6
    y = table(c, inv, 700, first[:45])
    c.setFont("Helvetica", 8)
    c.drawString(450, y - 10, "Suite page 2 ...")
    c.showPage()
    tpl_header_small(c, inv, page=2)
    y = table(c, inv, 700, first[45:])
    totals_box(c, inv, y - 30)
    bank_block(c, inv, 40, 130)
    legal_footer(c, inv, rng)


def tpl_header_small(c: Canvas, inv: SynthInvoice, page: int) -> None:
    c.setFont("Helvetica-Bold", 12)
    c.drawString(40, 800, inv.vendor.name)
    c.setFont("Helvetica", 8)
    c.drawString(40, 788, inv.vendor.address)
    c.drawString(400, 800, f"Facture {inv.invoice_number or ''} - page {page}/2")
    c.drawString(400, 788, f"du {fmt_date(inv.invoice_date, inv.date_style)}")
    if inv.due_date:
        c.drawString(400, 776, f"échéance {fmt_date(inv.due_date, inv.date_style)}")
    c.drawString(40, 760, f"Client : {inv.customer.name} - {inv.customer.address}")


def repeat_lines(inv: SynthInvoice) -> SynthInvoice:
    """Multi-page : 6 fois les lignes, totaux recalculés."""
    lines = inv.lines * 6
    subtotal = money(sum((line.amount for line in lines), start=type(inv.subtotal)()))
    tax = money(subtotal * inv.tax_rate / 100)
    inv.lines = lines
    inv.subtotal, inv.tax_amount, inv.total = subtotal, tax, subtotal + tax
    return inv


def main() -> None:
    out = Path(sys.argv[1])
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 15
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(4242)
    pool = [p for p in make_vendor_pool(rng, size=16) if p.country == "FR"]
    issued: list[SynthInvoice] = []
    templates = [tpl_entete, tpl_colonnes, tpl_multipage]
    for i in range(1, n + 1):
        inv = build_invoice(i, rng, pool, issued, REF, [])
        issued.append(inv)
        tpl = templates[(i - 1) % 3]
        if tpl is tpl_multipage:
            inv = repeat_lines(inv)
            inv.lines = inv.lines[: len(inv.lines) // 6]  # vérité : lignes non répétées inutiles
        pdf = out / f"{inv.id}.pdf"
        c = Canvas(str(pdf), pagesize=A4)
        if tpl is tpl_multipage:
            full = SynthInvoice.from_truth(inv.truth())
            tpl_multipage(c, full, rng)
        else:
            tpl(c, inv, rng)
        c.showPage()
        c.save()
        truth = inv.truth()
        truth["ref_date"] = REF.isoformat()
        truth["template"] = tpl.__name__
        if tpl is not tpl_multipage and i % 2 == 0:
            png = out / f"{inv.id}.png"
            truth["scan"] = degrade(pdf, png, rng, severity=rng.uniform(0.2, 0.8))
            pdf.unlink()
            truth["file"] = png.name
        else:
            truth["scan"] = None
            truth["file"] = pdf.name
        (out / f"{inv.id}.truth.json").write_text(
            json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
        )
    print(f"{n} factures dans {out}")


if __name__ == "__main__":
    main()
