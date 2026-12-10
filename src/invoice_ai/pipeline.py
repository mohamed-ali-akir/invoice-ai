"""Pipeline de bout en bout pour une facture : OCR → extraction LLM → normalisation → règles
→ ancrage → décision.

Le chargeur OCR et l'extracteur sont injectés : les tests passent un extracteur factice, la
production passe `LlmExtractor`.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from invoice_ai.domain.decision import decide
from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.grounding import (
    FieldEvidence,
    currency_issues,
    ground,
    grounding_issues,
    label_issues,
)
from invoice_ai.domain.models import Invoice, Issue, RawInvoice, Status
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.domain.rules import RuleContext, validate
from invoice_ai.extraction.extractor import ExtractionError, Extractor
from invoice_ai.extraction.ollama import OllamaError

Loader = Callable[[Path], OcrDocument]


@dataclass
class Result:
    source: str
    status: Status
    raw: RawInvoice | None = None
    invoice: Invoice | None = None
    issues: list[Issue] = field(default_factory=list)
    evidence: dict[str, FieldEvidence] = field(default_factory=dict)
    document: OcrDocument | None = None
    timings: dict[str, float] = field(default_factory=dict)
    error: str | None = None
    retryable: bool = False
    """Échec passager (serveur du modèle injoignable) : le document peut repartir en file."""

    def field_confidence(self) -> dict[str, float]:
        """Confiance par champ (0..1) : ancrage × confiance OCR, ramenée à 0 si une règle le met
        en erreur."""
        confidence = {path: ev.confidence for path, ev in self.evidence.items()}
        for issue in self.issues:
            if issue.field and issue.severity == "error":
                confidence[issue.field] = 0.0
        return confidence


HIDDEN_SAMPLE_CHARS = 40
"""Longueur de l'extrait de texte invisible cité dans le message."""


def hidden_text_issues(document: OcrDocument) -> list[Issue]:
    """Texte présent dans le fichier mais invisible à l'œil : signe de fraude, révision humaine."""
    if not document.hidden_text:
        return []
    text = " ".join(document.hidden_text)
    sample = text if len(text) <= HIDDEN_SAMPLE_CHARS else text[:HIDDEN_SAMPLE_CHARS] + "…"
    count = len(document.hidden_text)
    return [
        Issue(
            code="hidden_text",
            field=None,
            severity="error",
            message=f"texte invisible ignoré ({count} mot{'s' if count > 1 else ''}) : {sample}",
        )
    ]


def text_layer_mismatch_issues(document: OcrDocument) -> list[Issue]:
    """Identifiant de la couche texte que la page rendue ne montre pas : le PDF dit autre chose
    que ce que l'œil lit, signe de fraude, révision humaine."""
    return [
        Issue(
            code="text_layer_mismatch",
            field=None,
            severity="error",
            message=f"identifiant de la couche texte absent de la page rendue (OCR) : {value}",
        )
        for value in document.text_layer_mismatch
    ]


def process_document(
    path: Path, *, loader: Loader, extractor: Extractor, context: RuleContext
) -> Result:
    timings: dict[str, float] = {}

    def timed[T](step: str, action: Callable[[], T]) -> T:
        start = time.perf_counter()
        try:
            return action()
        finally:
            timings[step] = time.perf_counter() - start

    source = str(path)
    try:
        document = timed("ocr", lambda: loader(path))
    except (OSError, ValueError, RuntimeError) as exc:
        return Result(source, "failed", timings=timings, error=f"lecture impossible : {exc}")
    if not document.words:
        return Result(
            source, "failed", document=document, timings=timings, error="aucun texte lisible"
        )

    try:
        raw = timed("extraction", lambda: extractor.extract(document))
    except (ExtractionError, OllamaError) as exc:
        return Result(
            source,
            "failed",
            document=document,
            timings=timings,
            error=f"extraction : {exc}",
            retryable=isinstance(exc, OllamaError),
        )

    raw, filled = fill_missing_ids(raw, document.text)
    normalized = normalize(raw)
    evidence = ground(raw, document)
    issues = (
        hidden_text_issues(document)
        + text_layer_mismatch_issues(document)
        + filled
        + normalized.issues
        + validate(normalized.invoice, context)
        + grounding_issues(evidence)
        + label_issues(evidence, document)
        + currency_issues(normalized.invoice.currency, document)
    )
    decision = decide(issues)
    return Result(
        source=source,
        status=decision.status,
        raw=raw,
        invoice=normalized.invoice,
        issues=issues,
        evidence=evidence,
        document=document,
        timings=timings,
    )
