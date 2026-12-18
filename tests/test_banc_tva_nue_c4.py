"""Banc mesuré : du texte banal ne doit pas passer pour un n° de TVA sans étiquette.

Chaque n° de TVA trouvé sur une page à couche texte déclenche une relecture Tesseract (0,4 s par
page). Les pays à clé faible (BG, CZ, DE, DK…) valident 5 à 20 % des suites de chiffres au hasard :
une référence de commande ou un mot « de », « si », « el » mis en majuscules suffisaient à
déclencher. Le banc génère, graine fixe, des lignes banales de facture et mesure le taux de pages
qui déclenchent une relecture sans porter de vrai identifiant.
"""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest
from stdnum import iban as std_iban
from stdnum.eu import vat as std_vat
from stdnum.iban import calc_check_digits

from invoice_ai.ocr.crosscheck import identifiers

COUNTRIES = [
    "AT",
    "BE",
    "BG",
    "CY",
    "CZ",
    "DE",
    "DK",
    "EE",
    "EL",
    "ES",
    "FI",
    "FR",
    "HR",
    "HU",
    "IE",
    "IT",
    "LT",
    "LU",
    "LV",
    "MT",
    "NL",
    "PL",
    "PT",
    "RO",
    "SE",
    "SI",
    "SK",
    "XI",
]
WORDS = ("de", "si", "el", "be", "es", "it", "at", "lu", "pl", "pt", "se", "fi")
MAX_RATE = 0.005
LINES = 2000


def digits(rng: random.Random, low: int, high: int) -> str:
    return "".join(rng.choice("0123456789") for _ in range(rng.randint(low, high)))


def grouped_amount(rng: random.Random) -> str:
    return " ".join(f"{rng.randint(0, 999):03d}" for _ in range(rng.randint(2, 3)))


def banal_line(rng: random.Random) -> str:
    cc = rng.choice(COUNTRIES)
    letters = "".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(2))
    templates = [
        lambda: f"Commande {cc} {digits(rng, 8, 12)}",
        lambda: f"Virement {rng.choice(WORDS)} {grouped_amount(rng)} EUR",
        lambda: f"Acompte {rng.choice(WORDS)} {rng.randint(1, 999)} {grouped_amount(rng)} EUR reçu",
        lambda: f"Bon de livraison {rng.choice([cc, letters])} {digits(rng, 4, 10)}",
        lambda: f"Facture n° {cc}-{rng.randint(2020, 2026)}-{digits(rng, 4, 6)}",
        lambda: f"Réf. {cc}-{digits(rng, 8, 11)} {digits(rng, 2, 4)} pièces",
        lambda: f"Article {cc} {digits(rng, 5, 6)} {digits(rng, 4, 5)}",
        lambda: f"Si {digits(rng, 8, 10)} unités, remise de {rng.randint(1, 30)} %",
    ]
    return rng.choice(templates)()


def glued_line(rng: random.Random) -> str:
    """Référence collée au code pays : la forme qu'un fraudeur choisit pour un n° de TVA, donc
    relue même pour un pays à clé faible. Mesurée à part, sans seuil bloquant."""
    cc = rng.choice(COUNTRIES)
    templates = [
        lambda: f"Commande {cc}{digits(rng, 8, 12)}",
        lambda: f"Facture {cc}{digits(rng, 8, 12)} du 12/06/2026",
        lambda: f"Réf {cc}{digits(rng, 8, 12)}",
    ]
    return rng.choice(templates)()


def split_iban_page(rng: random.Random) -> tuple[str, str]:
    """IBAN de clé juste coupé sur deux lignes : le début ne doit pas passer pour une TVA."""
    sizes = {"CZ": 20, "DE": 18, "SK": 20, "PL": 24, "HU": 24, "SI": 15, "DK": 14, "FI": 14}
    cc = rng.choice(sorted(sizes))
    iban = ""
    while not std_iban.is_valid(iban):
        bban = digits(rng, sizes[cc], sizes[cc])
        iban = cc + calc_check_digits(cc + "00" + bban) + bban
    grouped = " ".join(iban[i : i + 4] for i in range(0, len(iban), 4))
    cut = rng.choice([14, 19])
    return f"IBAN : {grouped[:cut]}\n{grouped[cut:].strip()}", iban


PAGE_WITH_VAT = "Total HT 1 000,00 EUR\nTVA 20 % 200,00 EUR\nTotal TTC 1 200,00 EUR"
"""Le cas réel : la page porte le total de TVA, loin de la ligne banale."""


GLUED_MAX_RATE = 0.15
"""Plafond d'alerte des jetons collés : au-delà, le coût OCR explose (0,4 s par page relue)."""


def false_trigger_rate(page: str = "", make: Callable[[random.Random], str] = banal_line) -> float:
    rng = random.Random(20261218)
    triggered = 0
    for _ in range(LINES):
        if identifiers(f"{make(rng)}\n\n{page}"):
            triggered += 1
    return triggered / LINES


@pytest.mark.parametrize("page", ["", PAGE_WITH_VAT], ids=["ligne seule", "page avec TVA"])
def test_banal_lines_rarely_trigger_a_reread(page: str) -> None:
    rate = false_trigger_rate(page)
    print(f"taux de déclenchement sur {LINES} lignes banales espacées : {rate:.2%}")
    assert rate <= MAX_RATE


def test_glued_banal_tokens_stay_under_the_alert_ceiling() -> None:
    rate = false_trigger_rate(PAGE_WITH_VAT, glued_line)
    print(f"taux de déclenchement sur {LINES} jetons collés banals : {rate:.2%}")
    assert rate <= GLUED_MAX_RATE


@pytest.mark.parametrize("vat", ["DE811128135", "DE129273398", "PL5260001246"])
@pytest.mark.parametrize("page", ["{vat}", "Dupont GmbH\n{vat}", "Dupont GmbH\nBerlin {vat}"])
def test_glued_weak_key_vat_without_label_is_read(page: str, vat: str) -> None:
    assert std_vat.is_valid(vat)
    assert identifiers(page.format(vat=vat)) == (vat,)


@pytest.mark.parametrize(
    "page",
    [
        "Dupont GmbH\nUSt DE129273398 Berlin",
        "Dupont GmbH\nDE129273398 (USt-IdNr.)",
        "N° intracommunautaire de TVA\nDK13585628",
        "DE 129 273 398",
    ],
)
def test_weak_key_vat_next_to_its_word_or_grouped_is_read(page: str) -> None:
    assert len(identifiers(page)) == 1


@pytest.mark.parametrize("seed", range(40))
def test_split_iban_start_is_not_a_vat_number(seed: int) -> None:
    page, iban = split_iban_page(random.Random(seed))
    assert identifiers(page) == (iban,)


@pytest.mark.parametrize(
    "line",
    ["Acompte de 470 643 087 EUR recu", "Bon de livraison BG 2026061201", "Commande PT 12345 6789"],
)
def test_reviewer_cases_do_not_trigger(line: str) -> None:
    found = identifiers(line)
    assert found == ()


def test_reviewer_split_iban_gives_the_iban_only() -> None:
    iban = "CZ8677128867579554935333"
    found = identifiers("IBAN : CZ86 7712 8867\n5795 5493 5333")
    assert found == (iban,)


@pytest.mark.parametrize(
    "written",
    [
        "FR-40303265045",
        "FR.40.303.265.045",
        "FR40 303 265 045",
        "FR40 303 265 045",
        "FR40 303 265 045",
        "FR 40303265045",
    ],
)
def test_separators_between_groups_are_read(written: str) -> None:
    assert identifiers(f"Dupont SARL {written}") == ("FR40303265045",)
