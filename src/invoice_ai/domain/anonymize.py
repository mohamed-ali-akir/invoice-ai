"""Données personnelles et bancaires d'une page de facture, à masquer avant de constituer un lot
de vraies factures (pilote, mesure T2).

On masque ce qui identifie une personne ou un compte : IBAN, BIC, SIREN, SIRET, n° de TVA,
courriel, téléphone, nom précédé d'une civilité, et les termes donnés par l'opérateur (nom du
client, adresse). On garde ce qu'il faut annoter : montants, taux, dates, n° de facture.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from stdnum.eu import vat as std_vat
from stdnum.fr import siren as std_siren
from stdnum.fr import siret as std_siret

from invoice_ai.domain.document import BBox, OcrPage, OcrWord
from invoice_ai.domain.iban import is_iban

VAT_COUNTRIES = (
    "AT|BE|BG|CY|CZ|DE|DK|EE|EL|ES|FI|FR|HR|HU|IE|IT|LT|LU|LV|MT|NL|PL|PT|RO|SE|SI|SK|XI"
)
CIVILITY = (
    r"(?i:\b(?:M\.|(?:Mme|Mlle|Mr|Mrs|Ms|Dr|Me|Pr)\b\.?"
    r"|(?:Monsieur|Madame|Mademoiselle|Ma[îi]tre|Docteur|Professeur)\b))"
)
NAME_WORD = r"(?:(?:de|du|des|le|la|d['’]|van|von|di|da)\s*)*[A-ZÀ-Ý][\w'’-]*"
PHONE_INTERNATIONAL = r"(?:\(\+\d{1,3}\)|\+\d{1,3}|\b00\d{1,3})(?:[\s.-]?\(0\))?(?:[\s.-]?\d){8,12}"
PHONE_FRENCH = r"\b0\s?[1-9](?:[\s.-]?\d{2}){4}\b"

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b")),
    ("bic", re.compile(r"(?i:\b(?:bic|swift)\b)\s*[:：]?\s*[A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?\b")),
    ("tva", re.compile(rf"\b(?:{VAT_COUNTRIES})(?:[\s.]?[0-9A-Z]){{8,12}}\b")),
    ("siret", re.compile(r"(?<![\d,.])\d{3}[\s.]?\d{3}[\s.]?\d{3}[\s.]?\d{5}(?![\d,])")),
    ("siren", re.compile(r"(?<![\d,.])\d{3}[\s.]?\d{3}[\s.]?\d{3}(?![\d,])")),
    ("courriel", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
    ("telephone", re.compile(PHONE_INTERNATIONAL + "|" + PHONE_FRENCH)),
    ("nom", re.compile(CIVILITY + rf"\s+{NAME_WORD}(?:\s+{NAME_WORD}){{0,3}}")),
)
"""Un SIREN de 9 chiffres ne doit pas avaler un montant : ni virgule ni point décimal autour.
Un n° de TVA commence par un code pays de l'Union : « FA202604120001 » est un n° de facture."""


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


CHECKED: dict[str, Callable[[str], bool]] = {
    "iban": lambda v: " " in v or is_iban(v),
    "siren": lambda v: bool(std_siren.is_valid(_digits(v))),
    "siret": lambda v: bool(std_siret.is_valid(_digits(v))),
    "tva": lambda v: bool(std_vat.is_valid(re.sub(r"[\s.]", "", v))),
}
"""Clé de contrôle juste exigée : sans elle, un nombre ou un n° de facture n'est pas masqué. Un
IBAN écrit par groupes de quatre est masqué même mal lu (clé fausse après OCR)."""


@dataclass(frozen=True)
class Masked:
    kind: str
    bbox: BBox


def _line_text(words: list[OcrWord]) -> tuple[str, list[tuple[int, int]]]:
    spans, parts, position = [], [], 0
    for word in words:
        spans.append((position, position + len(word.text)))
        parts.append(word.text)
        position += len(word.text) + 1
    return " ".join(parts), spans


MIN_TERM = 3
"""Un terme plus court masquerait des syllabes partout ; la commande le signale."""


def _term_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    cleaned = sorted(
        {t.strip() for t in terms if t and len(t.strip()) >= MIN_TERM}, key=len, reverse=True
    )
    if not cleaned:
        return None
    alternatives = [r"\s+".join(map(re.escape, t.split())) for t in cleaned]
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.I)


def sensitive_words(page: OcrPage, terms: Iterable[str] = ()) -> list[Masked]:
    """Boîtes des mots à masquer sur la page, avec la nature de la donnée. Un mot touché en
    partie par une donnée sensible est masqué en entier. Un scan est cherché dans ses deux lectures :
    un IBAN reconnu par une seule est masqué."""
    extra = _term_pattern(terms)
    patterns = [*PATTERNS, *((("terme", extra),) if extra else ())]
    masked: dict[BBox, str] = {}
    for line in (line for reading in page.readings() for line in reading.lines()):
        text, spans = _line_text(line)
        for kind, pattern in patterns:
            for found in pattern.finditer(text):
                check = CHECKED.get(kind)
                if check and not check(found.group(0)):
                    continue
                for word, (start, end) in zip(line, spans, strict=True):
                    if start < found.end() and found.start() < end:
                        masked.setdefault(word.bbox, kind)
    return [Masked(kind, bbox) for bbox, kind in masked.items()]
