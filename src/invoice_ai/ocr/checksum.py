"""IBAN et n° de TVA d'une page scannée, relus à la lumière de leur clé de contrôle.

Une clé juste prouve la lecture : une faute d'OCR ne la garde juste qu'une fois sur 97 environ.
Les mots d'un identifiant de clé juste deviennent donc sûrs, quelle que soit la confiance de
Tesseract. Quand la clé est fausse, les lettres et signes que l'OCR met à la place d'un chiffre
(« FRS] » pour « FR51 ») sont essayés comme chiffres ; la correction n'est gardée que si une seule
écriture donne une clé juste. Un chiffre lu pour un autre n'est jamais corrigé : il y aurait trop
d'écritures possibles, donc trop de clés justes par hasard.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from itertools import product

from invoice_ai.domain.document import OcrWord
from invoice_ai.domain.iban import is_iban
from invoice_ai.ocr.crosscheck import is_proven_vat

PROVEN = 0.95
"""Confiance d'un mot dont la clé de contrôle prouve la lecture."""
MAX_DOUBTS = 5
"""Lettres ambiguës au plus dans un identifiant : 2^5 écritures, dont la forme du pays (chiffres,
lettres) n'en laisse passer que quelques-unes."""
_DIGIT_FOR = {
    **dict.fromkeys("OQD", "0"),
    **dict.fromkeys("IL|][!", "1"),
    "Z": "2",
    **dict.fromkeys("S$", "5"),
    "G": "6",
    "B": "8",
}
_SEPARATORS = frozenset(" \t\u00a0\u202f.-_:;,'’*")

_KINDS: tuple[tuple[range, Callable[[str], bool]], ...] = (
    (range(15, 35), is_iban),
    (range(8, 15), is_proven_vat),
)
"""Longueurs possibles et contrôle de la clé : IBAN, puis n° de TVA intracommunautaire."""


_LABEL = re.compile(
    r"(?:IBAN|TVA|VAT)(?:INTRA[A-Z]*|N[°Oº]?|NUM[EÉ]RO|NUMBER|ID|REG[A-Z]*|CEE|UE)*$"
)
"""« N° TVA intracommunautaire : » juste avant l'identifiant, séparateurs retirés. « TVA sur les
débits, facture FA-2025… » n'en est pas une."""
_OTHER_COUNTRIES = frozenset({"FI", "GR", "HR"})

Position = tuple[int, int]
"""Mot, caractère dans le mot."""


def _writings(text: str, labelled: bool) -> Iterator[str]:
    """Écritures possibles d'une lecture : chaque lettre ambiguë vaut elle-même ou son chiffre, un
    signe (« ] ») ne vaut que son chiffre. Un code de pays à une lettre de « FR » (« PR ») peut
    aussi être la France, mais seulement derrière « TVA » ou « IBAN » : « FA-2025-0001336 » est un
    n° de facture, dont la clé tombe juste par hasard."""
    body = text[2:]
    if sum(char in _DIGIT_FOR for char in body) > MAX_DOUBTS:
        return
    countries = [text[:2]] if text[:2].isascii() and text[:2].isalpha() else []
    near_france = (text[0] == "F" or text[1] == "R") and text[:2] not in _OTHER_COUNTRIES
    if labelled and near_france:
        countries.append("FR")
    choices = [
        (_DIGIT_FOR[c],) if c in _DIGIT_FOR and not c.isalnum() else (c, _DIGIT_FOR.get(c, c))
        for c in body
    ]
    for country, *writing in product(countries, *(dict.fromkeys(choice) for choice in choices)):
        yield country + "".join(writing)


def _proven(text: str, labelled: bool) -> str | None:
    """La seule écriture de clé juste, ou None s'il n'y en a aucune ou plusieurs : « FRG9… » peut
    avoir une clé juste par hasard quand la page porte « FR69… »."""
    for lengths, is_valid in _KINDS:
        if len(text) in lengths:
            valid = {writing for writing in (text, *_writings(text, labelled)) if is_valid(writing)}
            if len(valid) == 1:
                return valid.pop()
    return None


def _characters(words: list[OcrWord]) -> list[tuple[str, Position]]:
    return [
        (char.upper(), (w, c))
        for w, word in enumerate(words)
        for c, char in enumerate(word.text)
        if char not in _SEPARATORS and len(char.upper()) == 1
    ]


def _check_line(words: list[OcrWord]) -> list[OcrWord]:
    """La ligne, identifiants de clé juste corrigés et rendus sûrs. Un identifiant commence avec un
    mot (ou après « IBAN », « TVA » collé devant) et finit avec un mot."""
    chars = _characters(words)
    text = "".join(char for char, _ in chars)
    starts = [
        i
        for i, (_, (_, c)) in enumerate(chars)
        if c == 0 or text[:i].endswith(("IBAN", "TVA", "VAT"))
    ]
    ends = [
        i + 1
        for i, (_, (w, _)) in enumerate(chars)
        if i + 1 == len(chars) or chars[i + 1][1][0] != w
    ]
    checked = list(words)
    done = 0
    for start in starts:
        if start < done:
            continue
        labelled = _LABEL.search(text[max(0, start - 40) : start]) is not None
        for end in reversed(ends):
            value = _proven(text[start:end], labelled) if end > start else None
            if value is None:
                continue
            for new, (_, (w, c)) in zip(value, chars[start:end], strict=True):
                word = checked[w]
                written = (
                    word.text
                    if word.text[c].upper() == new
                    else word.text[:c] + new + word.text[c + 1 :]
                )
                checked[w] = replace(word, text=written, confidence=max(word.confidence, PROVEN))
            done = end
            break
    return checked


def check_identifiers(words: Iterable[OcrWord]) -> tuple[OcrWord, ...]:
    """Mots de la page, ligne par ligne, identifiants corrigés et prouvés par leur clé."""
    lines: dict[int, list[OcrWord]] = {}
    for word in words:
        lines.setdefault(word.line, []).append(word)
    return tuple(
        word
        for line in lines.values()
        for word in _check_line(sorted(line, key=lambda w: w.bbox.left))
    )
