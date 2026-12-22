"""Contrat entre l'OCR et le reste du système : le texte lu, mot par mot, avec sa confiance.

Produit par `invoice_ai.ocr`, consommé par l'extraction (texte envoyé au LLM) et par la validation
(ancrage des valeurs extraites, confiance OCR par champ, surlignage dans l'interface).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

SourceKind = Literal["text_layer", "ocr", "xml"]


@dataclass(frozen=True)
class BBox:
    """Boîte en pixels de l'image de la page (origine en haut à gauche)."""

    left: int
    top: int
    width: int
    height: int


@dataclass(frozen=True)
class OcrWord:
    text: str
    confidence: float
    """Entre 0 et 1. Vaut 1 pour un mot lu dans la couche texte d'un PDF numérique."""
    bbox: BBox
    line: int
    """Numéro de ligne dans la page (ordre de lecture), pour reconstituer le texte."""


@dataclass(frozen=True)
class OcrPage:
    number: int
    width: int
    height: int
    words: tuple[OcrWord, ...]
    first_reading: tuple[OcrWord, ...] | None = None
    """Mots de la première lecture d'un scan, si une seconde y a ajouté des mots ou en a changé."""

    def readings(self) -> tuple[OcrPage, ...]:
        """La page, puis la même telle que la première lecture l'a vue si une seconde l'a changée."""
        if self.first_reading is None:
            return (self,)
        return self, replace(self, words=self.first_reading, first_reading=None)

    def lines(self) -> list[list[OcrWord]]:
        grouped: dict[int, list[OcrWord]] = {}
        for word in self.words:
            grouped.setdefault(word.line, []).append(word)
        return [sorted(ws, key=lambda w: w.bbox.left) for _, ws in sorted(grouped.items())]

    @property
    def text(self) -> str:
        return "\n".join(" ".join(w.text for w in line) for line in self.lines())


@dataclass(frozen=True)
class OcrDocument:
    source: str
    kind: SourceKind
    pages: tuple[OcrPage, ...]
    hidden_text: tuple[str, ...] = ()
    """Mots de la couche texte écartés car invisibles sur la page rendue (sans encre, hors page,
    microscopiques), dans l'ordre de lecture."""
    text_layer_mismatch: tuple[str, ...] = ()
    """Identifiants (IBAN, n° de TVA) de la couche texte que la relecture OCR de la page rendue
    ne retrouve pas : la couche texte dit autre chose que ce qui est dessiné."""

    def readings(self) -> tuple[OcrDocument, ...]:
        """Le document, et le même tel que la première lecture l'a vu. Une alerte levée sur le texte
        de l'une des deux compte : une confiance nulle n'arrête que les valeurs extraites."""
        pages = tuple(page.readings()[-1] for page in self.pages)
        return (self,) if pages == self.pages else (self, replace(self, pages=pages))

    @property
    def first_text(self) -> str:
        """Texte de la première lecture : une recherche par motif y rend ce qu'elle rendrait sans
        la seconde, qui a pu réécrire l'étiquette (« Facturé à ») ou la valeur."""
        return self.readings()[-1].text

    @property
    def text(self) -> str:
        return "\n\n".join(page.text for page in self.pages)

    @property
    def words(self) -> list[OcrWord]:
        return [word for page in self.pages for word in page.words]

    @property
    def mean_confidence(self) -> float:
        words = self.words
        if not words:
            return 0.0
        return sum(w.confidence for w in words) / len(words)
