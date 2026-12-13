"""Banc des mentions ordinaires : une facture française propre, avec ses CGV et ses pieds de page
courants, ne déclenche aucun filet sur le texte de la page.

Chaque filet ajouté ou élargi (acompte non lu, TVA écrite, rectificative, autoliquidation…) doit
garder ce banc muet. Un faux signal trouvé par une relecture y est ajouté comme clause.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.grounding import unread_mentions
from invoice_ai.domain.models import LineItem
from invoice_ai.domain.rules import validate
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page

ORDINARY = plain(
    subtotal=Decimal(500), tax_amount=Decimal(100), tax_rate=Decimal(20), total=Decimal(600)
)
PAGE = (
    "FACTURE N° FA-2026-0412\nDate : 05/12/2026\nPrestation de conseil 500,00\n"
    "Total HT 500,00\nTVA 20 % 100,00\nTotal TTC 600,00 €\n"
)

CLAUSES = [
    # Paiement, pénalités, indemnité (relecture 25).
    "Pénalités au taux légal sur le montant dû ; indemnité forfaitaire : 40,00 €",
    "En cas de retard, pénalités sur le reste dû et une indemnité de 40,00 euros",
    "A payer à réception. Frais de relance : 15,00 € par rappel.",
    "Tout montant dû non réglé à l'échéance sera majoré de frais fixes de 15,00 €",
    "Solde dû à réception ; minimum de facturation 50,00 € HT",
    # CGV fusionnées avec la colonne des totaux par la couche texte (relecture 25).
    "Les acomptes versés restent acquis. TVA 20 % 100,00",
    "Les acomptes versés restent acquis. Total HT 500,00",
    # Rectificative citée dans les CGV ou pour un autre document (relecture 25).
    "Toute demande de facture rectificative doit intervenir sous 8 jours.",
    "Sauf erreur de notre part, aucune facture rectificative ne sera émise.",
    "Cette facture électronique remplace la facture papier.",
    "La présente facture annule et remplace notre devis D-12.",
    # Mentions courantes.
    "En cas de retard de paiement, pénalités au taux de 3 fois le taux d'intérêt légal et "
    "indemnité forfaitaire pour frais de recouvrement de 40,00 €",
    "Escompte pour paiement anticipé : néant",
    "Aucun escompte ne sera accordé pour paiement anticipé.",
    "Conditions de paiement : 30 jours fin de mois",
    "Paiement par virement à réception de facture",
    "Option pour le paiement de la TVA d'après les débits",
    "Réserve de propriété jusqu'au paiement intégral du prix",
    "Un acompte de 30 % est demandé à la commande",
    "Montant à régler : 600,00 €",
    "Net à payer 600,00 €",
    "Reste à payer : 0,00 € (réglé par carte)",
]


@pytest.mark.parametrize("clause", CLAUSES)
def test_ordinary_clause_triggers_no_page_check(clause: str) -> None:
    assert unread_mentions(ORDINARY, page(PAGE + clause)) == []


@pytest.mark.parametrize(
    "description",
    [
        "Abonnement logiciel trimestriel, facturé à l'avance",
        "Location photocopieur - trimestre payable à l'avance",
        "Loyer du 3e trimestre 2026, payable d'avance",
    ],
)
def test_billed_in_advance_is_not_a_deposit(description: str) -> None:
    inv = plain(line_items=[LineItem(description=description, amount=Decimal(1000))])
    assert ("deposit_invoice_probable", "document_type") not in codes(validate(inv, CTX))
