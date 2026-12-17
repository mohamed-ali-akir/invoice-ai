"""Caviardage d'une vraie facture pour le lot du pilote : chaque page est rendue en image, les
données sensibles (`domain.anonymize`) sont couvertes d'un rectangle noir, et le résultat est un
PDF fait d'images seules, sans couche texte : rien de masqué ne reste sélectionnable."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from PIL import ImageDraw

from invoice_ai.domain.anonymize import sensitive_words
from invoice_ai.ocr.loader import load_document_with_images

PAD = 3
"""Marge autour de chaque mot masqué, en pixels : une boîte OCR serrée laisse dépasser l'encre."""


@dataclass(frozen=True)
class RedactionReport:
    source: str
    output: Path
    pages: int
    masked: dict[str, int]
    """Nombre de mots masqués par nature (iban, siret, courriel…), jamais leurs valeurs."""


def redact(path: Path, output: Path, terms: Iterable[str] = ()) -> RedactionReport:
    """Caviarde `path` dans `output`. Le nom de sortie est choisi par l'appelant : le nom du
    fichier d'origine (« facture-dupont-jean.pdf ») peut lui-même identifier le client."""
    terms = tuple(terms)
    loaded = load_document_with_images(path)
    counts: Counter[str] = Counter()
    images = []
    for page, image in zip(loaded.document.pages, loaded.images, strict=True):
        canvas = image.convert("RGB")
        draw = ImageDraw.Draw(canvas)
        for item in sensitive_words(page, terms):
            box = item.bbox
            draw.rectangle(
                (
                    box.left - PAD,
                    box.top - PAD,
                    box.left + box.width + PAD,
                    box.top + box.height + PAD,
                ),
                fill="black",
            )
            counts[item.kind] += 1
        images.append(canvas)
    if not images:
        raise ValueError(f"{path.name} : aucune page lisible")
    output.parent.mkdir(parents=True, exist_ok=True)
    images[0].save(output, save_all=True, append_images=images[1:], resolution=200.0)
    return RedactionReport(path.name, output, len(images), dict(sorted(counts.items())))
