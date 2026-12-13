"""Défauts trouvés par la relecture neuve n° 13 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import title_issues, unread_mentions
from invoice_ai.domain.models import RawInvoice, RawParty
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.domain.rules import validate
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page

# 1. Titre de facture ailleurs qu'en début de ligne ---------------------------------------------


@pytest.mark.parametrize(
    "top",
    [
        "Plomberie Martin SARL FACTURE\nN° de facture : FA-2026-118\n"
        "Bon de livraison n° BL-5521 du 28/11/2026",
        "Plomberie Martin SARL FACTURE\nDevis n° D-2026-014 du 02/11/2026",
        "LE BISTROT\nTICKET N° 4521\nRécapitulatif TVA",
        "Cabinet Durand\nNote d'honoraires n° 12\nRelevé des diligences",
        "EDF\nVotre facture d'électricité\nRelevé de votre compteur",
    ],
)
def test_invoice_title_anywhere_in_the_line_wins(top: str) -> None:
    assert title_issues("invoice", page(f"{top}\nTotal TTC 1 200,00")) == []


@pytest.mark.parametrize(
    ("top", "kind"),
    [
        ("Plomberie Martin SARL AVOIR\nN° AV-12", "credit_note"),
        ("Plomberie Martin SARL FACTURE D'ACOMPTE\nN° AC-3", "prepayment"),
    ],
)
def test_credit_note_or_deposit_title_on_the_right_is_still_checked(top: str, kind: str) -> None:
    for read in ("invoice", None):
        issues = title_issues(read, page(f"{top}\nTotal TTC 1 200,00"))  # type: ignore[arg-type]
        assert [i.code for i in issues] == ["document_type_unconfirmed"]
        assert kind in issues[0].message


# 2. Facture payée par carte ou en ligne : solde nul --------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Payé par carte le 02/12/2026 1 200,00 €\nSolde à payer : 0,00 €",
        "Reste à payer 0,00 €",
        "Montant déjà réglé : 1 200,00 €",
        "Facture acquittée - déjà payée par prélèvement",
        "Escompte 2 % pour paiement sous 8 jours, net à payer 1 176,00 €",
    ],
)
def test_paid_invoice_or_discount_wording_is_not_a_deposit(line: str) -> None:
    text = f"FACTURE N° FA-1\nTotal TTC 1 200,00 €\n{line}"
    assert unread_mentions(plain(), page(text)) == []


def test_amount_due_zero_without_deposit_is_a_paid_invoice() -> None:
    inv = plain(amount_due=Decimal(0))
    assert ("amount_due_mismatch", "amount_due") not in codes(validate(inv, CTX))


def test_wrong_amount_due_still_flagged() -> None:
    inv = plain(amount_due=Decimal(900))
    assert ("amount_due_mismatch", "amount_due") in codes(validate(inv, CTX))


# 5. Faux n° de TVA repris du texte -------------------------------------------------------------


@pytest.mark.parametrize("text", ["TVA EUR 1 234.56", "TVA art 293 B du CGI", "TVA 20 % 200,00"])
def test_text_that_is_not_a_vat_number_is_not_taken(text: str) -> None:
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="X")), text)
    assert raw.vendor.vat_id is None
