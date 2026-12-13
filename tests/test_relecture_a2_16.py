"""Défauts trouvés par la relecture neuve n° 16 (lot A2), figés avant correction."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import ground, label_issues, unread_mentions
from invoice_ai.domain.models import RawInvoice, RawParty
from invoice_ai.domain.normalize import compact_id, document_type, parse_amount, parse_date
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.extraction.extractor import SYSTEM_PROMPT as PROMPT
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page


def labels(raw: RawInvoice, text: str) -> list[tuple[str, str | None]]:
    document = page(text)
    return [(i.code, i.field) for i in label_issues(ground(raw, document), document)]


# B1. « TVA incluse », « hors TVA » -------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Total TTC (TVA incluse) 1 800,00 €",
        "Montant total TVA comprise 1 800,00 €",
        "Total incl. VAT 1 800,00 €",
    ],
)
def test_total_including_vat_label(line: str) -> None:
    raw = RawInvoice(total="1 800,00 €")
    assert labels(raw, f"FACTURE N° FA-1\n{line}") == []


@pytest.mark.parametrize(
    "line",
    ["Total hors TVA 1 500,00 €", "Total HT (hors TVA) 1 500,00 €", "Total excl. VAT 1 500,00"],
)
def test_subtotal_excluding_vat_label(line: str) -> None:
    raw = RawInvoice(subtotal=line.split("VAT")[-1].split(")")[-1].replace("TVA", "").strip())
    assert labels(raw, f"FACTURE N° FA-1\n{line}") == []


def test_vat_label_still_flags_a_swapped_total() -> None:
    raw = RawInvoice(total="300,00 €")
    assert labels(raw, "FACTURE N° FA-1\nTVA 20 % 300,00 €") == [("label_mismatch", "total")]


# B2. Micro-entrepreneur : seul un « Total HT » -------------------------------------------------


def test_franchise_invoice_total_next_to_the_subtotal_label() -> None:
    raw = RawInvoice(subtotal="500,00 €", total="500,00 €")
    text = "FACTURE N° FA-1\nTotal HT 500,00 €\nTVA non applicable, art. 293 B du CGI"
    assert labels(raw, text) == []


def test_total_next_to_the_subtotal_label_with_vat_is_still_flagged() -> None:
    raw = RawInvoice(total="500,00 €", tax_amount="100,00 €")
    text = "FACTURE N° FA-1\nTotal HT 500,00 €\nTVA 20 % 100,00 €"
    assert ("label_mismatch", "total") in labels(raw, text)


def test_prompt_copies_the_only_total_of_a_vat_free_invoice() -> None:
    assert "TVA non applicable" in PROMPT


# B3. IBAN masqué ou du client ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Mode de règlement : prélèvement SEPA\nIBAN : FR76 3000 4XXX XXXX XXXX XXXX 189",
        "Vos coordonnées bancaires\nTitulaire : Martin SAS\nIBAN : FR76 3000 6000 0112 3456 7890 189",
        "Prélèvement SEPA sur le compte\nIBAN FR76 3000 6000 0112 3456 7890 189",
    ],
)
def test_masked_or_customer_iban_is_not_the_vendor_one(text: str) -> None:
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Orange")), text)
    assert raw.vendor.iban is None


def test_vendor_iban_for_transfer_is_still_taken() -> None:
    text = "Règlement par virement\nIBAN : FR14 2004 1010 0505 0001 3M02 606"
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Dupont")), text)
    assert raw.vendor.iban == "FR1420041010050500013M02606"


# M1. Clauses de CGV ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "lines",
    [
        "Acompte versé non remboursable. Indemnité forfaitaire de recouvrement : 40,00 €",
        "Escompte 2 % pour paiement anticipé\nNet à payer sous 8 jours : 1 764,00 €",
    ],
)
def test_terms_clauses_are_not_a_deposit(lines: str) -> None:
    text = f"FACTURE N° FA-1\nTotal TTC 1 200,00 €\n{lines}"
    assert unread_mentions(plain(), page(text)) == []


# M2. Étiquette recopiée avec le n° de TVA ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "TVA intra FR40303265045",
        "TVA intra. : FR 40 303 265 045",
        "Identifiant TVA : FR40303265045",
    ],
)
def test_copied_vat_label_is_removed(text: str) -> None:
    assert compact_id(text) == "FR40303265045"


# M4. « Bon de livraison / Facture » ------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    ["BON DE LIVRAISON / FACTURE", "Facture - Bon de livraison", "Bon de livraison valant facture"],
)
def test_delivery_note_and_invoice_title_is_an_invoice(title: str) -> None:
    assert document_type(title) == "invoice"


def test_statement_of_invoices_stays_other() -> None:
    assert document_type("Relevé de factures") == "other"
    assert document_type("BON DE LIVRAISON N° BL-1") == "other"


# M5. Formats -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("1 500,00 € H.T.", Decimal("1500.00")),
        ("1 800,00 € T.T.C.", Decimal("1800.00")),
        ("1 500,00-", Decimal("-1500.00")),
        ("1 500,00", Decimal("1500.00")),
    ],
)
def test_amount_formats(text: str, value: Decimal) -> None:
    parsed = parse_amount(text, "fr")
    assert (parsed.value, parsed.error) == (value, None)


@pytest.mark.parametrize("text", ["02-déc-2026", "02 déc. 2026", "2-dec-26"])
def test_date_with_abbreviated_month_and_dashes(text: str) -> None:
    assert parse_date(text, "fr").value == date(2026, 12, 2)
