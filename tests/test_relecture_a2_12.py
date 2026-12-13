"""Défauts trouvés par la relecture neuve n° 12 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import reverse_charge_text_issues, title_issues, unread_mentions
from invoice_ai.domain.models import RawInvoice, RawParty
from invoice_ai.domain.normalize import document_type
from invoice_ai.domain.patterns import fill_missing_ids
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page

# 1. Faux « acompte non lu » sur des mentions de paiement ordinaires ----------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Reste à payer : 1 200,00 €",
        "Net à payer au 31/12/2026 : 1 200,00 €",
        "Montant net à payer à 30 jours : 1 200,00 €",
        "Net à payer sous 45 jours fin de mois",
        "Conditions de règlement : net à payer à 30 jours",
        "Acomptes versés : néant",
        "Acompte versé : 0,00 €",
    ],
)
def test_ordinary_payment_wordings_are_not_a_deposit(line: str) -> None:
    inv = plain()
    text = f"FACTURE N° FA-1\nTotal HT 1 000,00 €\nTVA 20 % 200,00 €\nTotal TTC 1 200,00 €\n{line}"
    assert unread_mentions(inv, page(text)) == []


def test_a_real_deposit_is_still_flagged() -> None:
    inv = plain()
    text = "Total TTC 1 200,00 €\nAcompte versé le 01/10/2026 300,00 €\nNet à payer 900,00 €"
    assert [i.code for i in unread_mentions(inv, page(text))] == ["deposit_unread"]


# 2. Titre « autre » trouvé dans l'en-tête du fournisseur --------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        "Dépannage - Installation - Devis gratuit",
        "Devis gratuit sous 48 h",
        "Bon de livraison n° BL-5521 du 28/11/2026",
    ],
)
def test_supplier_slogan_or_reference_above_the_invoice_title(header: str) -> None:
    document = page(f"Dupont Plomberie SARL\n{header}\nFACTURE N° FA-2026-118\nTotal TTC 1 200,00")
    assert title_issues("invoice", document) == []


# 3. Ticket, note, reçu : des factures ----------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "TICKET",
        "Ticket de caisse",
        "Reçu",
        "Note",
        "Note d'hôtel",
        "Addition",
        "Receipt",
        "Situation de travaux n°3",
    ],
)
def test_ticket_and_note_titles_are_invoices(title: str) -> None:
    assert document_type(title) == "invoice"


def test_credit_note_wordings_still_win() -> None:
    assert document_type("Note de crédit n° 4") == "credit_note"


# 4. Achat intracommunautaire, n° de TVA et mention non lus ------------------------------------


@pytest.mark.parametrize(
    "mention",
    [
        "VAT 0 % - Tax exempt intra-Community supply",
        "Intra-community delivery, VAT exempt",
        "Steuerfreie innergemeinschaftliche Lieferung",
        "Steuerschuldnerschaft des Leistungsempfängers",
        "Livraison intracommunautaire de biens",
    ],
)
def test_reverse_charge_wordings_in_english_and_german(mention: str) -> None:
    issues = reverse_charge_text_issues(None, page(f"Rechnung 2026-77\n{mention}"))
    assert [i.code for i in issues] == ["reverse_charge_unread"]


def test_plain_french_vat_number_label_is_not_reverse_charge() -> None:
    text = "N° TVA intracommunautaire : FR83404833048\nTVA 20 % 200,00 €"
    assert reverse_charge_text_issues(None, page(text)) == []


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("VAT ID: DE136695976", "DE136695976"),
        ("VAT Reg. No.: DE136695976", "DE136695976"),
        ("USt-IdNr.: DE136695976", "DE136695976"),
        ("N° TVA intracom. : FR83404833048", "FR83404833048"),
    ],
)
def test_vat_number_labels(label: str, value: str) -> None:
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="X")), f"Muster GmbH\n{label}")
    assert raw.vendor.vat_id == value


# 5. N° de TVA du client repris comme celui du fournisseur -------------------------------------


def test_customer_vat_number_is_not_taken_for_the_vendor() -> None:
    text = (
        "Client : Martin SAS\nN° TVA intracommunautaire : FR83404833048\n"
        "Dupont Plomberie SARL - TVA FR40303265045"
    )
    raw = RawInvoice(
        vendor=RawParty(name="Dupont Plomberie SARL"),
        customer=RawParty(name="Martin SAS", vat_id="FR83404833048"),
    )
    filled, _ = fill_missing_ids(raw, text)
    assert filled.vendor.vat_id == "FR40303265045"
    alone, _ = fill_missing_ids(raw, "Client : Martin SAS\nN° TVA : FR 83 404833048")
    assert alone.vendor.vat_id is None


def test_customer_siren_excludes_its_vat_number() -> None:
    raw = RawInvoice(vendor=RawParty(name="X"), customer=RawParty(name="Y", siren="404 833 048"))
    filled, _ = fill_missing_ids(raw, "N° TVA intracommunautaire : FR83404833048")
    assert filled.vendor.vat_id is None


def test_amount_due_with_cents_still_compared() -> None:
    inv = plain(subtotal=Decimal(10000), tax_amount=Decimal(2000), total=Decimal(12000))
    text = "Total TTC 12 000,00 €\nNet à payer au 31/12/2026 : 8 400,00 €"
    assert [i.code for i in unread_mentions(inv, page(text))] == ["deposit_unread"]
