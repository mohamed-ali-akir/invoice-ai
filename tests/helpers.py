"""Outils partagés par les tests : chargeur de PDF et extracteur oracle."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.models import RawInvoice
from invoice_ai.ocr import load_document
from invoice_ai.synth.model import SynthInvoice
from invoice_ai.synth.raw import oracle_raw


def text_layer(path: Path) -> OcrDocument:
    """Le vrai chargeur (couche texte des PDF : boîtes réelles, sans Tesseract)."""
    return load_document(path)


@dataclass
class OracleExtractor:
    """Extracteur parfait : lit la vérité terrain à côté du document."""

    tamper: dict[str, Any] | None = None

    def extract(self, document: OcrDocument) -> RawInvoice:
        truth_path = Path(document.source).with_suffix(".truth.json")
        truth = json.loads(truth_path.read_text(encoding="utf-8"))
        raw = oracle_raw(SynthInvoice.from_truth(truth))
        return raw.model_copy(update=self.tamper or {})
