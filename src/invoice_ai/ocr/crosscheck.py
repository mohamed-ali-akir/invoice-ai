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
from stdnum.eu import vat as std_vat

from invoice_ai.domain.iban import is_iban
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
_SEPARATOR = "[ \t.\\-  ]"
_BARE_VAT = re.compile(
    r"(?<![0-9A-Za-z])(?=((?:AT|BE|BG|CY|CZ|DE|DK|EE|EL|ES|FI|FR|HR|HU|IE|IT|LT|LU|LV|MT|NL|PL"
    rf"|PT|RO|SE|SI|SK|XI){_SEPARATOR}?[0-9A-Z]+(?:{_SEPARATOR}[0-9A-Z]+){{0,6}}))"
)
"""N° de TVA intracommunautaire sans étiquette : code pays d'un État membre, en majuscules dans le
texte d'origine (« de », « si » ne comptent pas), puis des groupes de caractères séparés par une
espace (insécable comprise), un point ou un tiret. Les correspondances se chevauchent
(anticipation) : « FR40303265045 FR03552081317 » donne les deux."""
_WEAK_KEY: dict[str, frozenset[int]] = {
    "BG": frozenset({9, 10}),
    "CZ": frozenset({8, 9, 10}),
    "DE": frozenset({9}),
    "DK": frozenset({8}),
    "EE": frozenset({9}),
    "EL": frozenset({9}),
    "FI": frozenset({8}),
    "HR": frozenset({11}),
    "HU": frozenset({8}),
    "LV": frozenset({11}),
    "MT": frozenset({8}),
    "PL": frozenset({10}),
    "PT": frozenset({9}),
    "RO": frozenset(range(2, 11)),
    "SI": frozenset({8}),
    "SK": frozenset({10}),
    "XI": frozenset({9, 12}),
}
"""Pays dont la clé valide plus de 2 % des suites de chiffres tirées au hasard (mesuré : de 2,3 %
pour MT à 19 % pour BG), avec le nombre de chiffres de leur n° de TVA. Un jeton collé
(« DE811128135 ») de la bonne longueur est relu : c'est la forme qu'un fraudeur choisit, et une
relecture en trop ne coûte que 0,4 s. Une forme espacée ou découpée demande une preuve de plus."""
_VAT_WORD = re.compile(r"\b(?:TVA|VAT|USt|IVA|BTW|MwSt)\b", re.I)
_GROUPS = re.compile(r"[0-9A-Z]+")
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
        value = _longest_valid_prefix(match.group(), is_iban, _MIN_IBAN)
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


def _typical_grouping(written: str) -> bool:
    """Chiffres écrits en au moins trois groupes de 2 à 4 caractères (« DE 129 273 398 »,
    « DK 12 34 56 78 ») ; une référence (« PT 12345 6789 ») ne l'est pas."""
    groups = _GROUPS.findall(written[2:])
    return len(groups) >= 3 and all(2 <= len(group) <= 4 for group in groups)


def _bare_vat_ids(line: str, ibans: Iterable[str], vat_word: bool) -> list[str]:
    """N° de TVA de clé juste écrits sans « TVA » ni « VAT » devant.

    Le n° est pris en entier, jusqu'à la fin d'un groupe suivie d'autre chose qu'une lettre ou un
    chiffre : jamais un préfixe tronqué jusqu'à tomber sur une clé juste. Un n° pris dans un IBAN
    n'en est pas un (le début « CZ86 7712 8867 » peut avoir une clé de TVA juste). Pour un pays à
    clé faible (`_WEAK_KEY`), un jeton collé de la longueur du pays suffit ; une forme espacée ou
    découpée demande aussi un groupement typique ou un mot « TVA », « VAT »… sur la ligne ou celle
    du dessus (`vat_word`) : presque toute facture porte « TVA » quelque part, ce n'est donc pas
    une preuve à l'échelle de la page (banc `tests/test_banc_tva_nue_c4.py`)."""
    found: list[str] = []
    for match in _BARE_VAT.finditer(line):
        written = match.group(1)
        ends = [group.end() + 2 for group in _GROUPS.finditer(written[2:])]
        for end in reversed(ends):
            following = line[match.start() + end : match.start() + end + 1]
            value = compact(written[:end])
            if following.isalnum() or len(value) < _MIN_VAT:
                continue
            if not std_vat.is_valid(value) or any(value in iban for iban in ibans):
                continue
            lengths = _WEAK_KEY.get(value[:2])
            glued = written[:end] == value and value[2:].isdigit()
            if (
                lengths is None
                or (glued and len(value) - 2 in lengths)
                or vat_word
                or _typical_grouping(written[:end])
            ):
                found.append(value)
            break
    return found


def identifiers(text: str) -> tuple[str, ...]:
    """IBAN et n° de TVA du texte (étiquetés ou non), ligne par ligne, sans doublon, dans l'ordre
    de lecture. Un IBAN
    coupé sur deux lignes est cherché dans leur réunion, seulement si aucune des deux n'en porte
    déjà un (sinon la suite de la ligne pourrait former un faux IBAN de clé juste)."""
    found: dict[str, None] = {}
    lines = text.splitlines()
    for index, line in enumerate(lines):
        above = lines[index - 1] if index else ""
        vat_word = _VAT_WORD.search(f"{above}\n{line}") is not None
        ibans = _ibans(line)
        values = [*ibans, *_vat_ids(line)]
        following = lines[index + 1] if index + 1 < len(lines) else ""
        if following and not ibans and not _ibans(following):
            ibans = _ibans(line + following)
            values += ibans
        values += _bare_vat_ids(line, ibans, vat_word)
        for value in values:
            found.setdefault(value, None)
    return tuple(found)


def _confusable(a: str, b: str) -> bool:
    return frozenset((a, b)) in OCR_CONFUSIONS


def is_proven_vat(value: str) -> bool:
    """N° de TVA dont la clé juste prouve la lecture. Exclus : pays à clé faible, Pays-Bas (les deux
    derniers chiffres n'y sont pas couverts) et clé française à lettres (une lettre lue pour un
    chiffre y passe une fois sur onze)."""
    if value[:2] in _WEAK_KEY or value[:2] == "NL":
        return False
    return std_vat.is_valid(value) and (value[:2] != "FR" or value[2:4].isdigit())


def _is_identifier(value: str) -> bool:
    return is_iban(value) or std_vat.is_valid(value)


def is_read(identifier: str, ocr_text: str) -> bool:
    """Vrai si un passage du texte OCR compacté de même longueur ne diffère de l'identifiant que
    par `MAX_EDITS` confusions d'OCR au plus. Ni ajout ni retrait : un caractère manquant ou en
    trop n'est pas une lecture de cet identifiant.

    Un passage différent qui est lui-même un IBAN ou un n° de TVA de clé juste n'est pas une
    lecture : c'est un autre identifiant dessiné sur la page. Un fraudeur peut choisir un IBAN de
    clé juste qui ne diffère du légitime que par des caractères que l'OCR confond (« …7890143 »
    et « …7890I43 ») ; une faute de lecture, elle, casse presque toujours la clé (mod 97 : une
    à deux substitutions la gardent juste environ une fois sur 97). Limite : si Tesseract lit
    mal l'IBAN dessiné, le passage n'a plus de clé juste et un IBAN proche de la couche texte
    passe de nouveau pour une faute de lecture."""
    text = compact(ocr_text)
    if identifier in text:
        return True
    size = len(identifier)
    for start in range(len(text) - size + 1):
        window = text[start : start + size]
        pairs = [(a, b) for a, b in zip(identifier, window, strict=True) if a != b]
        if (
            len(pairs) <= MAX_EDITS
            and all(_confusable(a, b) for a, b in pairs)
            and not _is_identifier(window)
        ):
            return True
    return False


def unread(identifiers: Iterable[str], ocr_text: str) -> tuple[str, ...]:
    """Identifiants de la couche texte absents du texte OCR de la même page."""
    return tuple(value for value in identifiers if not is_read(value, ocr_text))
