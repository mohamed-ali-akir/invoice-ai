"""Défauts trouvés par la relecture neuve n° 10 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from invoice_ai.cli import main
from invoice_ai.domain.grounding import reverse_charge_text_issues, unread_mentions
from invoice_ai.domain.models import LineItem, RawInvoice
from invoice_ai.domain.normalize import normalize
from invoice_ai.export import csv_text
from tests.test_export import approved_store
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page


def found(issues: list) -> list:  # type: ignore[type-arg]
    return [(i.code, i.field) for i in issues]


# B1. CSV : HT net de la remise ou du port appliqués après le sous-total ------------------------


def test_csv_subtotal_follows_late_discount_and_shipping() -> None:
    discount = plain(
        line_items=[LineItem(amount=Decimal(1000))],
        subtotal=Decimal(1000),
        discount=Decimal(100),
        tax_amount=Decimal(180),
        total=Decimal(1080),
    )
    assert (
        csv_text([(1, discount)], ("ht", "tva", "ttc")).splitlines()[1] == "900,00;180,00;1080,00"
    )
    shipping = plain(
        subtotal=Decimal(100), charges=Decimal(15), tax_amount=Decimal(23), total=Decimal(138)
    )
    assert csv_text([(1, shipping)], ("ht", "tva", "ttc")).splitlines()[1] == "115,00;23,00;138,00"


# B2. Facture rectificative dont la référence n'est pas lue -------------------------------------


def test_corrected_invoice_on_the_page_without_reference_is_flagged() -> None:
    text = "FACTURE RECTIFICATIVE N° FR-2026-012\nAnnule et remplace la facture FA-2026-007"
    assert ("correction_unread", "refers_to") in found(unread_mentions(plain(), page(text)))
    read = plain(refers_to="FA-2026-007")
    assert ("correction_unread", "refers_to") not in found(unread_mentions(read, page(text)))


# B3. Acompte et net à payer sur la page mais pas lus -------------------------------------------


def test_deposit_on_the_page_but_not_read_is_flagged() -> None:
    text = "Total TTC 12 000,00 €\nAcompte versé - 3 600,00 €\nNet à payer 8 400,00 €"
    inv = plain(subtotal=Decimal(10000), tax_amount=Decimal(2000), total=Decimal(12000))
    assert ("deposit_unread", "prepaid") in found(unread_mentions(inv, page(text)))
    read = inv.model_copy(update={"prepaid": Decimal(3600), "amount_due": Decimal(8400)})
    assert ("deposit_unread", "prepaid") not in found(unread_mentions(read, page(text)))
    ordinary = page("Total TTC 1 200,00 €\nNet à payer 1 200,00 €")
    assert found(unread_mentions(plain(), ordinary)) == []


# M1. Code postal ou montant qui ressemble à « 283-2 » ------------------------------------------


@pytest.mark.parametrize(
    "text", ["Dupont SARL 28320 Gallardon", "Commande CMD-28324", "Total HT 2832,00 €"]
)
def test_numbers_looking_like_283_2_are_not_reverse_charge(text: str) -> None:
    assert reverse_charge_text_issues(None, page(text)) == []


def test_article_283_2_is_still_reverse_charge() -> None:
    issues = reverse_charge_text_issues(None, page("TVA due par le preneur, art. 283-2 du CGI"))
    assert len(issues) == 1


# M2. TVA écrite sur la page mais pas lue -------------------------------------------------------


def test_vat_on_the_page_but_not_read_is_flagged() -> None:
    inv = plain(subtotal=None, tax_rate=None, tax_amount=None, total=Decimal(250))
    text = "Menu 250,00 €\nDont TVA 10 % 22,73 €\nTotal TTC 250,00 €"
    assert ("tax_unread", "tax_amount") in found(unread_mentions(inv, page(text)))
    exempt = page("TVA non applicable, art. 293 B du CGI\nTotal 250,00 €")
    assert ("tax_unread", "tax_amount") not in found(unread_mentions(inv, exempt))


# M3. Le CSV ne prend pas de numéro d'écriture au FEC -------------------------------------------


def test_fec_numbering_starts_at_one_after_a_csv(tmp_path: Path) -> None:
    approved_store(tmp_path)
    data = ["--data", str(tmp_path)]
    assert main(["export", "csv", "--out", str(tmp_path / "c.csv"), *data]) == 0
    fec = tmp_path / "f.txt"
    assert main(["export", "fec", "--out", str(fec), *data]) == 0
    numbers = {line.split("|")[2] for line in fec.read_text(encoding="utf-8").splitlines()[1:]}
    assert numbers == {"1"}


# M4. Indemnité forfaitaire recopiée avec son texte ---------------------------------------------


@pytest.mark.parametrize(
    "text", ["40€ (art. D.441-5 C. com.)", "Indemnité forfaitaire : 40 €", "quarante euros"]
)
def test_recovery_fee_written_with_its_text(text: str) -> None:
    result = normalize(RawInvoice(recovery_fee=text))
    assert result.invoice.recovery_fee == Decimal(40)
    assert [i for i in result.issues if i.severity != "info"] == []
