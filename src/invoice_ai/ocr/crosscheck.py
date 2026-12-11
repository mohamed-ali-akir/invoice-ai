"""Couche texte contrôlée par l'OCR : un IBAN ou un n° de TVA lu dans la couche texte d'un PDF doit
aussi se lire sur la page rendue.

La couche texte peut dire autre chose que le dessin sans qu'aucun mot soit sans encre
(`ocr.visibility`) : texte en mode de rendu 3 posé sur l'image d'un autre IBAN, texte blanc posé
sur un texte noir, glyphes dont la table ToUnicode est trafiquée. Tesseract relit la page rendue ;
seuls les identifiants sont comparés, car ce sont eux qu'un fraudeur remplace, et seules les pages
qui en portent sont relues (mesuré : 0,4 s par page A4 à 200 DPI, contre 0,02 s sans relecture).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

import numpy as np
from stdnum import iban as std_iban
from stdnum.eu import vat as std_vat

from invoice_ai.domain.patterns import VAT
from invoice_ai.ocr.preprocess import Gray

INK_GAIN = 4
MAX_EDITS = 2
"""Substitutions tolérées entre l'identifiant et le texte OCR, seulement entre caractères que
l'OCR confond (`OCR_CONFUSIONS`) : deux chiffres changés font un autre IBAN de clé juste."""
OCR_CONFUSIONS = frozenset(
    frozenset(pair)
    for pair in ("0O", "0D", "0Q", "1I", "1L", "2Z", "5S", "9S", "6G", "8B", "OD", "OQ", "IL")
)
_IBAN_SHAPE = re.compile(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}")
_MIN_IBAN = 15
_MIN_VAT = 8


def darken_ink(gray: Gray) -> Gray:
    """Encre assombrie (écart au blanc × `INK_GAIN`) : l'analyse de mise en page de Tesseract
    ignore une ligne gris clair (#CCCCCC) qu'un lecteur lit sans peine."""
    ink = (255 - gray.astype(np.int16)) * INK_GAIN
    return np.asarray(255 - np.clip(ink, 0, 255), dtype=np.uint8)


_GROUPING = re.compile(r"[\s.\-/_]")


def compact(text: str) -> str:
    """Texte sans espaces ni séparateurs de groupes (« FR76-3000.6000 » → « FR7630006000 »),
    comme le fait `domain.normalize.compact_id` pour la valeur extraite."""
    return _GROUPING.sub("", text).upper()


def _longest_valid_prefix(value: str, is_valid: Callable[[str], bool], shortest: int) -> str | None:
    for end in range(len(value), shortest - 1, -1):
        if is_valid(value[:end]):
            return value[:end]
    return None


def _ibans(line: str) -> list[str]:
    """IBAN de clé juste, avec ou sans étiquette, espaces de groupement retirés."""
    text = compact(line)
    found: list[str] = []
    position = 0
    while match := _IBAN_SHAPE.search(text, position):
        value = _longest_valid_prefix(match.group(), std_iban.is_valid, _MIN_IBAN)
        if value is None:
            position = match.start() + 1
            continue
        found.append(value)
        position = match.start() + len(value)
    return found


def _vat_ids(line: str) -> list[str]:
    """N° de TVA étiquetés (motif de `domain.patterns`), réduits au plus long préfixe valide."""
    found: list[str] = []
    for match in VAT.finditer(line):
        value = re.sub(r"[\s.-]", "", match.group(1)).upper()
        if any(char.isdigit() for char in value):
            found.append(_longest_valid_prefix(value, std_vat.is_valid, _MIN_VAT) or value)
    return found


def identifiers(text: str) -> tuple[str, ...]:
    """IBAN et n° de TVA du texte, ligne par ligne, sans doublon, dans l'ordre de lecture. Un IBAN
    coupé sur deux lignes est cherché dans leur réunion, seulement si aucune des deux n'en porte
    déjà un (sinon la suite de la ligne pourrait former un faux IBAN de clé juste)."""
    found: dict[str, None] = {}
    lines = text.splitlines()
    for index, line in enumerate(lines):
        values = [*_ibans(line), *_vat_ids(line)]
        following = lines[index + 1] if index + 1 < len(lines) else ""
        if following and not _ibans(line) and not _ibans(following):
            values += _ibans(line + following)
        for value in values:
            found.setdefault(value, None)
    return tuple(found)


def _confusable(a: str, b: str) -> bool:
    return frozenset((a, b)) in OCR_CONFUSIONS


def is_read(identifier: str, ocr_text: str) -> bool:
    """Vrai si un passage du texte OCR compacté de même longueur ne diffère de l'identifiant que
    par `MAX_EDITS` confusions d'OCR au plus. Ni ajout ni retrait : un caractère manquant ou en
    trop n'est pas une lecture de cet identifiant."""
    text = compact(ocr_text)
    if identifier in text:
        return True
    size = len(identifier)
    for start in range(len(text) - size + 1):
        window = text[start : start + size]
        pairs = [(a, b) for a, b in zip(identifier, window, strict=True) if a != b]
        if len(pairs) <= MAX_EDITS and all(_confusable(a, b) for a, b in pairs):
            return True
    return False


def unread(identifiers: Iterable[str], ocr_text: str) -> tuple[str, ...]:
    """Identifiants de la couche texte absents du texte OCR de la même page."""
    return tuple(value for value in identifiers if not is_read(value, ocr_text))
