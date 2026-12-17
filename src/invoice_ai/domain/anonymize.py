"""Données personnelles et bancaires d'une page de facture, à masquer avant de constituer un lot
de vraies factures (pilote, mesure T2).

On masque ce qui identifie une personne ou un compte : IBAN, BIC, SIREN, SIRET, n° de TVA,
courriel, téléphone, nom précédé d'une civilité, et les termes donnés par l'opérateur (nom du
client, adresse). On garde ce qu'il faut annoter : montants, taux, dates, n° de facture.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from stdnum.fr import siren as std_siren
from stdnum.fr import siret as std_siret

from invoice_ai.domain.document import BBox, OcrPage, OcrWord

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b")),
    ("bic", re.compile(r"(?i:\b(?:bic|swift)\b)\s*[:：]?\s*[A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?\b")),
    ("tva", re.compile(r"\b[A-Z]{2}[\s.]?[0-9A-Z]{2}[\s.]?\d{3}[\s.]?\d{3}[\s.]?\d{3}\b")),
    ("siret", re.compile(r"(?<![\d,.])\d{3}[\s.]?\d{3}[\s.]?\d{3}[\s.]?\d{5}(?![\d,])")),
    ("siren", re.compile(r"(?<![\d,.])\d{3}[\s.]?\d{3}[\s.]?\d{3}(?![\d,])")),
    ("courriel", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
    (
        "telephone",
        re.compile(r"(?:\+\d{2}\s?(?:\(0\)\s?)?\d|\b0\d)(?:[\s.-]?\d{2}){4}\b"),
    ),
    (
        "nom",
        re.compile(
            r"\b(?:M\.|Mme|Mlle|Monsieur|Madame|Mr\.?|Mrs\.?|Ms\.?)\s+"
            r"[A-ZÀ-Ý][\w'’-]+(?:\s+[A-ZÀ-Ý][\w'’-]+)?"
        ),
    ),
)
"""Un SIREN de 9 chiffres ne doit pas avaler un montant : ni virgule ni point décimal autour, et
sa clé de Luhn doit être juste (`CHECKED`)."""
CHECKED = {"siren": std_siren.is_valid, "siret": std_siret.is_valid}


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


def _term_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    cleaned = sorted({t.strip() for t in terms if t and len(t.strip()) >= 3}, key=len, reverse=True)
    if not cleaned:
        return None
    alternatives = [r"\s+".join(map(re.escape, t.split())) for t in cleaned]
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.I)


def sensitive_words(page: OcrPage, terms: Iterable[str] = ()) -> list[Masked]:
    """Boîtes des mots à masquer sur la page, avec la nature de la donnée. Un mot touché en
    partie par une donnée sensible est masqué en entier."""
    extra = _term_pattern(terms)
    patterns = [*PATTERNS, *((("terme", extra),) if extra else ())]
    masked: dict[OcrWord, str] = {}
    for line in page.lines():
        text, spans = _line_text(line)
        for kind, pattern in patterns:
            for found in pattern.finditer(text):
                check = CHECKED.get(kind)
                if check and not check(re.sub(r"\D", "", found.group(0))):
                    continue
                for word, (start, end) in zip(line, spans, strict=True):
                    if start < found.end() and found.start() < end:
                        masked.setdefault(word, kind)
    return [Masked(kind, word.bbox) for word, kind in masked.items()]
