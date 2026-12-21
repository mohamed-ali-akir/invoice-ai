"""Deux lectures de la même page réunies en une.

Tesseract lit la page de deux façons. La mise en page automatique (`--psm 3`) donne l'ordre de
lecture et les lignes, mais saute des blocs entiers (les totaux) et des chiffres seuls dans leur
colonne (la quantité « 1 »). Le texte épars (`--psm 11`) les retrouve, sans ordre ni lignes. La
première lecture fait foi pour l'ordre ; la seconde la confirme, la corrige là où elle est plus
sûre, et la complète.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import replace
from statistics import median

from invoice_ai.domain.document import BBox, OcrWord

Words = list[OcrWord]

CELL_GAP = 1.2
"""Blanc entre deux mots, en hauteurs de mot, au-delà duquel commence une autre cellule."""
COVER = 0.8
"""Part de la largeur d'une cellule que l'autre lecture doit couvrir pour la remplacer : elle ne
fait pas perdre l'étiquette (« Facture n° ») d'une valeur qu'elle lit mieux."""
ADDED_CONFIDENCE = 0.6
"""Confiance moyenne minimale d'une cellule vue par la seconde lecture seule : en dessous, c'est
le plus souvent une tache ou un logo."""
_DIGIT = re.compile(r"\d")
_READABLE = re.compile(r"\w")


def _right(box: BBox) -> int:
    return box.left + box.width


def _bottom(box: BBox) -> int:
    return box.top + box.height


def _around(words: Iterable[OcrWord]) -> BBox:
    boxes = [w.bbox for w in words]
    left, top = min(b.left for b in boxes), min(b.top for b in boxes)
    right, bottom = max(map(_right, boxes)), max(map(_bottom, boxes))
    return BBox(left, top, right - left, bottom - top)


def _inside(word: OcrWord, box: BBox) -> bool:
    """Le centre du mot tombe dans la boîte."""
    x = word.bbox.left + word.bbox.width / 2
    y = word.bbox.top + word.bbox.height / 2
    return box.left <= x <= _right(box) and box.top <= y <= _bottom(box)


def _text(words: Iterable[OcrWord]) -> str:
    """Texte sans espaces : les deux lectures ne coupent pas les mots pareil."""
    return "".join(w.text for w in words)


def _sureness(words: Words) -> float:
    """Confiance la plus basse parmi les mots qui portent un chiffre, sinon parmi tous."""
    return min(w.confidence for w in ([w for w in words if _DIGIT.search(w.text)] or words))


def cells(words: Iterable[OcrWord]) -> list[Words]:
    """Suites de mots voisins sur une même ligne, coupées aux grands blancs."""
    lines: dict[int, Words] = {}
    for word in words:
        lines.setdefault(word.line, []).append(word)
    found = []
    for line in lines.values():
        line.sort(key=lambda w: w.bbox.left)
        gap = CELL_GAP * median(w.bbox.height for w in line)
        cell = line[:1]
        for word in line[1:]:
            if word.bbox.left - _right(cell[-1].bbox) > gap:
                found.append(cell)
                cell = []
            cell.append(word)
        found.append(cell)
    return found


def _settle(cell: Words, facing: Words) -> Words:
    """La cellule après confrontation avec ce que l'autre lecture voit au même endroit."""
    if not facing:
        return cell
    if _text(cell) == _text(facing):
        settled = []
        for word in cell:
            same = [f.confidence for f in facing if _inside(f, word.bbox)]
            confidence = max(word.confidence, min(same, default=0.0))
            settled.append(replace(word, confidence=confidence))
        return settled
    if (
        _DIGIT.search(_text(facing))
        and _sureness(facing) > _sureness(cell)
        and _around(facing).width >= COVER * _around(cell).width
    ):
        return [replace(f, line=cell[0].line) for f in facing]
    return cell


def _distance(line: Words, box: BBox) -> float | None:
    """Blanc horizontal entre la boîte et la ligne, ou None si elles ne sont pas à la même
    hauteur."""
    middle = box.top + box.height / 2
    if not (median(w.bbox.top for w in line) <= middle <= median(_bottom(w.bbox) for w in line)):
        return None
    around = _around(line)
    return max(0, around.left - _right(box), box.left - _right(around))


def _place(lines: list[Words], cell: Words) -> None:
    """Range la cellule dans la ligne la plus proche à sa hauteur, sinon dans une ligne à elle,
    juste sous la plus basse de celles qui la surplombent."""
    box = _around(cell)
    gaps = [(gap, i) for i, line in enumerate(lines) if (gap := _distance(line, box)) is not None]
    if gaps:
        lines[min(gaps)[1]] += cell
        return
    above = [(_bottom(_around(line)), i) for i, line in enumerate(lines)]
    above = [(bottom, i) for bottom, i in above if bottom <= box.top + box.height / 2]
    lines.insert(max(above)[1] + 1 if above else 0, cell)


def merge(first: Sequence[OcrWord], second: Sequence[OcrWord]) -> tuple[OcrWord, ...]:
    """Mots de la première lecture, confirmés, corrigés et complétés par la seconde."""
    lines: dict[int, Words] = {}
    used: set[int] = set()
    for cell in cells(first):
        box = _around(cell)
        facing = [i for i, word in enumerate(second) if _inside(word, box)]
        used.update(facing)
        ordered = sorted((second[i] for i in facing), key=lambda w: w.bbox.left)
        lines.setdefault(cell[0].line, []).extend(_settle(cell, ordered))
    missed = [word for i, word in enumerate(second) if i not in used]
    placed = [lines[number] for number in sorted(lines)]
    for cell in sorted(cells(missed), key=lambda c: (_around(c).top, _around(c).left)):
        sure = sum(w.confidence for w in cell) / len(cell) >= ADDED_CONFIDENCE
        if sure and _READABLE.search(_text(cell)):
            _place(placed, cell)
    return tuple(replace(w, line=n) for n, line in enumerate(placed) for w in line)
