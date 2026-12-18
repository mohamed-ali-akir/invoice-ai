"""Banc B4 : `invoice_number_suspect` ne signale que la copie d'un autre identifiant de la facture.

Relecture de #61 : la règle signalait tout numéro portant « TVA », « RCS », « SWIFT »… et tout
numéro contenant le n° de TVA d'une partie. Seules comptent l'égalité (sans casse ni séparateurs)
avec le n° de TVA, l'IBAN, le SIREN ou le SIRET d'une partie, ou cette valeur précédée de son
étiquette (« N° TVA : FR61710562620 », inv-0050).
"""

from __future__ import annotations

from datetime import date

import pytest

from invoice_ai.domain.models import Invoice, Party
from invoice_ai.domain.rules import RuleContext, invoice_number_plausible

VAT = "FR61710562620"
IBAN = "FR7630006000011234567890189"
SIREN = "710562620"
SIRET = "71056262000015"
CUSTOMER_VAT = "FR40303265045"

NOT_SUSPECT = [
    "TVA-2026-01",
    "VAT-2026-01",
    "2026-TVA-0003",
    "RCS-0012",
    "IBAN-2026-01",
    "SWIFT-77",
    "FA-2026-0012",
    "F03065",
    "2026/123",
    "FR-INV-889",
    "FA-710562620-01",
    "710562620-0012",
    "20261234567890",
    "FR61710562620-1",
    "INV-VAT-2026-01",
    "TVA 2026",
    "SIRET-2026",
    "BIC-2026-01",
    "2026-01316",
    "FA/2026/0042",
    "INV-2026-000123",
    "F-2026-12-001",
    "FACT-71056262-0012",
    "N° 2026-118",
    "AV-2026-007",
    "2026120001",
    "FR2026-0042",
    # Numéros bâtis sur un identifiant, collés par un séparateur : de vrais numéros.
    "FR61710562620-03",
    "710562620/2026-12",
    "FR61710562620_7",
    "INV.710562620.4",
    "71056262000015-A",
]

SUSPECT = [
    "FR61710562620",
    "fr 61 710 562 620",
    "N° TVA : FR61710562620",
    "TVA intracommunautaire FR61710562620",
    "FR76 3000 6000 0112 3456 7890 189",
    "IBAN : FR76 3000 6000 0112 3456 7890 189",
    "710562620",
    "SIREN 710 562 620",
    "SIRET : 710 562 620 00015",
    "FR40303265045",
    "VAT No: FR40303265045",
    # 2e relecture de #61 : étiquettes hors de l'ancienne liste.
    "Numéro de TVA : FR61710562620",
    "N° TVA intracom : FR61710562620",
    "TVA Intra : FR61710562620",
    "Code IBAN : FR76 3000 6000 0112 3456 7890 189",
    "Siret n° 71056262000015",
    "Numéro SIREN 710562620",
    "N° TVA FR61710562620 / FA-12",
    # 3e relecture : libellés réels hors de toute liste de mots.
    "TVA Intra-communautaire : FR61710562620",
    "Identifiant TVA : FR61710562620",
    "N° identification TVA FR61710562620",
    "Invoice number: FR61710562620",
    "VAT Registration No. FR61710562620",
    "Tax ID: FR61710562620",
    "FR61710562620 RCS Paris",
    "SIRET : 71056262000015 RCS Paris",
    "N° TVA : FR61710562620 - FA-0012",
    "Facture FR61710562620",
]


def invoice(number: str) -> Invoice:
    return Invoice(
        invoice_number=number,
        vendor=Party(vat_id=VAT, iban=IBAN, siren=SIREN, siret=SIRET),
        customer=Party(vat_id=CUSTOMER_VAT),
    )


def suspect(number: str) -> bool:
    return bool(invoice_number_plausible(invoice(number), RuleContext(today=date(2026, 12, 1))))


@pytest.mark.grille("B4", "inv0050")
def test_invoice_number_bench() -> None:
    false_alarms = [n for n in NOT_SUSPECT if suspect(n)]
    missed = [n for n in SUSPECT if not suspect(n)]
    print(
        f"banc numéro : fausses alertes {len(false_alarms)}/{len(NOT_SUSPECT)}, "
        f"copies manquées {len(missed)}/{len(SUSPECT)}"
    )
    assert len(NOT_SUSPECT) >= 25 and len(SUSPECT) >= 6
    assert false_alarms == [], false_alarms
    assert missed == [], missed


@pytest.mark.grille("B4", "inv0050")
def test_siren_inside_a_french_vat_number_is_recognised_without_siren_field() -> None:
    """Facture sans SIREN imprimé à part : le SIREN se lit dans le n° de TVA français."""
    inv = Invoice(invoice_number="710562620", vendor=Party(vat_id=VAT))
    assert invoice_number_plausible(inv, RuleContext(today=date(2026, 12, 1)))
