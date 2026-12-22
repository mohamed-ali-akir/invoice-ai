"""Deux lectures de la même page réunies en une.

Tesseract lit la page de deux façons. La mise en page automatique (`--psm 3`) donne l'ordre de
lecture et les lignes, mais saute des blocs entiers (les totaux) et des chiffres seuls dans leur
colonne (la quantité « 1 »). Le texte épars (`--psm 11`) les retrouve, sans ordre ni lignes.

La seconde lecture complète la page et la fait douter ; elle ne rassure jamais. Les deux lectures
sont le même moteur sur la même image : elles se trompent souvent ensemble, et leur accord ne prouve
rien. Tout mot de la page réunie est donc un mot de la première lecture, inchangé, ou un mot
douteux.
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

ADDED_CONFIDENCE = 0.6
"""Confiance moyenne minimale d'une cellule vue par la seconde lecture seule : en dessous, c'est
le plus souvent une tache ou un logo."""
RIVAL = 0.5
"""Confiance à partir de laquelle une lecture contraire fait douter d'un nombre."""
DISPUTED = 0.0
"""Confiance d'un mot pris à la seconde lecture, ou d'un nombre qu'elle contredit.
Nulle : l'ancrage rend douteuse toute valeur qui en contient un (`domain.grounding`)."""
MAX_WORDS = 2000
"""Au-delà, la seconde lecture est ignorée : la fusion compare chaque cellule à tous ses mots, et une
vraie page en porte dix fois moins."""
MAX_LETTERS = 3
"""Suite de lettres qu'un nombre mal lu peut donner (« lO ») ; plus longue, c'est un mot."""
_DIGIT = re.compile(r"\d")
_READABLE = re.compile(r"\w")
_EDGES = " |[]_.,;:"
_SIGNS = frozenset("-−–")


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


def _overlap(a: OcrWord, b: OcrWord) -> bool:
    return _inside(a, b.bbox) or _inside(b, a.bbox)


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


def _places(mine: Words, theirs: Words) -> list[tuple[Words, Words]]:
    """Les deux lectures endroit par endroit : des mots qui se recouvrent, coupures comprises."""
    left, places = [*mine, *theirs], []
    side = [True] * len(mine) + [False] * len(theirs)
    waiting = set(range(len(left)))
    while waiting:
        found = [min(waiting)]
        waiting.discard(found[0])
        for i in found:
            near = [j for j in waiting if side[i] != side[j] and _overlap(left[i], left[j])]
            waiting.difference_update(near)
            found += near
        found.sort()
        places.append(
            ([left[i] for i in found if side[i]], [left[i] for i in found if not side[i]])
        )
    return places


def _doubtful(word: OcrWord) -> OcrWord:
    return replace(word, confidence=DISPUTED)


def _settle(cell: Words, facing: Words) -> Words:
    """La cellule après confrontation avec ce que l'autre lecture voit au même endroit. Seul un
    nombre est contesté : une étiquette reste telle que la première lecture l'écrit."""
    settled: Words = []
    missed: Words = []
    for ours, theirs in _places(cell, facing):
        texts = _text(ours), _text(theirs)
        if not ours:
            missed += [w for w in theirs if w.confidence >= RIVAL]
        elif (
            not theirs
            or not _DIGIT.search(texts[0] + texts[1])
            or texts[0].strip(_EDGES) == texts[1].strip(_EDGES)
            or (texts[0].isalpha() and len(texts[0]) > MAX_LETTERS)
        ):
            settled += ours
        elif _DIGIT.search(texts[1]) and _sureness(theirs) > _sureness(ours):
            settled += [_doubtful(w) for w in theirs]
        else:
            rival = _sureness(theirs) >= RIVAL
            settled += [_doubtful(w) for w in ours] if rival else ours
    return _completed(settled, missed) + [_doubtful(w) for w in missed if _touches_a_number(w)]


def _touches_a_number(word: OcrWord) -> bool:
    return bool(_DIGIT.search(word.text)) or word.text in _SIGNS


def _completed(words: Words, extra: Words) -> Words:
    """Un chiffre ou un signe que la première lecture n'a pas vu change le nombre qu'il touche :
    « 120,00 » était peut-être « 1 120,00 » ou « - 120,00 »."""
    extra = [e for e in extra if _touches_a_number(e)]

    def touched(word: OcrWord) -> bool:
        return any(
            max(word.bbox.left - _right(e.bbox), e.bbox.left - _right(word.bbox))
            <= CELL_GAP * word.bbox.height
            for e in extra
        )

    return [_doubtful(w) if _DIGIT.search(w.text) and touched(w) else w for w in words]


def _distance(line: Words, box: BBox) -> float | None:
    """Blanc horizontal entre la boîte et la ligne, ou None si elles ne sont pas à la même
    hauteur."""
    middle = box.top + box.height / 2
    if not (median(w.bbox.top for w in line) <= middle <= median(_bottom(w.bbox) for w in line)):
        return None
    around = _around(line)
    return max(0, around.left - _right(box), box.left - _right(around))


def _place(lines: list[Words], cell: Words) -> None:
    """Range la cellule dans une ligne à elle, juste sous la plus basse de celles qui la
    surplombent. Un nombre rejoint la ligne la plus proche à sa hauteur, qui porte son étiquette ;
    un texte, non : « pas d'escompte » n'est pas l'étiquette du total voisin."""
    box = _around(cell)
    gaps = [(gap, i) for i, line in enumerate(lines) if (gap := _distance(line, box)) is not None]
    if gaps and any(_touches_a_number(w) for w in cell):
        line = min(gaps)[1]
        lines[line] = _completed(lines[line], cell) + cell
        return
    above = [(_bottom(_around(line)), i) for i, line in enumerate(lines)]
    above = [(bottom, i) for bottom, i in above if bottom <= box.top + box.height / 2]
    lines.insert(max(above)[1] + 1 if above else 0, cell)


def merge(first: Sequence[OcrWord], second: Sequence[OcrWord]) -> tuple[OcrWord, ...]:
    """Mots de la première lecture, contrôlés et complétés par la seconde."""
    if max(len(first), len(second)) > MAX_WORDS:
        return tuple(first)
    lines: dict[int, Words] = {}
    used: set[int] = set()
    for cell in cells(first):
        # Un filet de tableau lu « | » est haut comme la page : il n'étend pas la cellule.
        box = _around([w for w in cell if _READABLE.search(w.text)] or cell)
        facing = [
            i
            for i, word in enumerate(second)
            if _inside(word, box) or any(_overlap(word, w) for w in cell)
        ]
        used.update(facing)
        ordered = sorted((second[i] for i in facing), key=lambda w: w.bbox.left)
        lines.setdefault(cell[0].line, []).extend(_settle(cell, ordered))
    missed = [word for i, word in enumerate(second) if i not in used]
    placed = [lines[number] for number in sorted(lines)]
    for cell in sorted(cells(missed), key=lambda c: (_around(c).top, _around(c).left)):
        sure = sum(w.confidence for w in cell) / len(cell) >= ADDED_CONFIDENCE
        if sure and (_READABLE.search(_text(cell)) or cell[0].text in _SIGNS):
            _place(placed, [_doubtful(word) for word in cell])
    return tuple(
        replace(w, line=n)
        for n, line in enumerate(placed)
        for w in sorted(line, key=lambda w: w.bbox.left)
    )
