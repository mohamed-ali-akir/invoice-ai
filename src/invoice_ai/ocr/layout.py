"""Reconstitution des lignes : regroupe des mots en lignes d'après leur position verticale."""

from __future__ import annotations

from collections.abc import Sequence

from invoice_ai.domain.document import BBox


def assign_lines(boxes: Sequence[BBox]) -> list[int]:
    """Numéro de ligne (0, 1, … de haut en bas) pour chaque boîte, dans l'ordre reçu.

    Deux mots sont sur la même ligne si le centre vertical de l'un tombe dans la hauteur de la
    ligne en cours (comparée à la première boîte de la ligne), ce qui tolère des polices de tailles
    différentes sur une même ligne.
    """
    order = sorted(range(len(boxes)), key=lambda i: boxes[i].top + boxes[i].height / 2)
    lines = [0] * len(boxes)
    current = -1
    anchor: BBox | None = None
    for index in order:
        box = boxes[index]
        center = box.top + box.height / 2
        if anchor is None or not (anchor.top <= center <= anchor.top + anchor.height):
            current += 1
            anchor = box
        lines[index] = current
    return lines
