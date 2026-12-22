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
    correction_mentions,
    currency_issues,
    drop_unwritten_line_adjustments,
    ground,
    grounding_issues,
    label_issues,
    reverse_charge_text_issues,
    sign_issues,
    tax_total_from_breakdown,
    title_issues,
    unit_price_from_row,
    unread_mentions,
)
from invoice_ai.domain.models import Invoice, Issue, RawInvoice, Status
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.domain.rules import RuleContext, validate
from invoice_ai.domain.structured import document_type_issues, xml_visible_issues
from invoice_ai.einvoice import EInvoiceError, embedded_xml, read_einvoice, read_xml_file
from invoice_ai.extraction.extractor import ExtractionError, Extractor
from invoice_ai.extraction.port import ModelError, ModelTimeout, ModelUnavailable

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
    model_unavailable: bool = False
    """Le serveur du modèle n'a pas servi la requête : la panne ne vient pas du document (O33)."""
    model_timeout: bool = False
    """Pas de réponse dans le délai : panne ou document trop lourd, le travailleur sonde le modèle."""
    structured: str | None = None
    """Facture lue dans son XML (`xml:factur-x/en16931`, `xml:ubl/en16931`) : aucun LLM."""

    def field_confidence(self) -> dict[str, float]:
        """Confiance par champ (0..1) : ancrage × confiance OCR, ramenée à 0 si une règle le met
        en erreur. Une valeur lue dans le XML vaut 1."""
        confidence = {path: ev.confidence for path, ev in self.evidence.items()}
        if self.structured and self.invoice is not None:
            confidence = {path: 1.0 for path in STRUCTURED_FIELDS}
        for issue in self.issues:
            if issue.field and issue.severity == "error":
                confidence[issue.field] = 0.0
        return confidence


STRUCTURED_FIELDS = (
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "vendor.name",
    "vendor.vat_id",
    "vendor.iban",
    "customer.name",
    "subtotal",
    "tax_rate",
    "tax_amount",
    "total",
)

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
    suffix = path.suffix.lower()
    xml: bytes | None = None
    try:
        if suffix == ".xml":
            xml = timed("xml", lambda: read_xml_file(path))
        elif suffix == ".pdf":
            xml = embedded_xml(path)
    except EInvoiceError as exc:
        return Result(source, "failed", timings=timings, error=str(exc))
    except (OSError, ValueError, RuntimeError) as exc:
        return Result(source, "failed", timings=timings, error=f"lecture impossible : {exc}")
    if xml is not None:
        return _structured(source, path, xml, loader=loader, context=context, timings=timings)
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
    except (ExtractionError, ModelError) as exc:
        return Result(
            source,
            "failed",
            document=document,
            timings=timings,
            error=f"extraction : {exc}",
            retryable=isinstance(exc, ModelError),
            model_unavailable=isinstance(exc, ModelUnavailable),
            model_timeout=isinstance(exc, ModelTimeout),
        )

    raw, filled = fill_missing_ids(raw, document.first_text)
    # Remises absentes de la page d'abord : une remise imprimée bloque ensuite toute réécriture
    # de la quantité ou du prix de sa ligne.
    raw, unwritten = drop_unwritten_line_adjustments(raw, document)
    raw, repriced = unit_price_from_row(raw, document)
    if repriced:
        # Prix réparé : le taux recopié en remise tombe s'il est désormais inutile.
        raw, unused = drop_unwritten_line_adjustments(raw, document)
        repriced += unused
    raw, tax_total = tax_total_from_breakdown(raw, document)
    filled += unwritten + repriced + tax_total
    normalized = normalize(raw)
    evidence = ground(raw, document)
    issues = (
        hidden_text_issues(document)
        + text_layer_mismatch_issues(document)
        + filled
        + normalized.issues
        + validate(normalized.invoice, context)
        + grounding_issues(evidence)
        + on_each_reading(
            document,
            lambda page: _page_issues(
                evidence if page is document else ground(raw, page), normalized.invoice, page
            ),
        )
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


def on_each_reading(
    document: OcrDocument, check: Callable[[OcrDocument], list[Issue]]
) -> list[Issue]:
    """Les alertes de chaque lecture de la page, une fois chacune. Sans la première lecture seule,
    un « 800,00 » relu « 800.00 » cacherait un net à payer, donc un acompte non lu."""
    issues: dict[tuple[str, str | None], Issue] = {}
    seen: list[Issue] = []
    for reading in document.readings():
        found = [i for i in check(reading) if (i.code, i.field) not in issues]
        seen += found
        issues.update({(i.code, i.field): i for i in found})
    return seen


def _page_issues(
    evidence: dict[str, FieldEvidence], invoice: Invoice, document: OcrDocument
) -> list[Issue]:
    return (
        sign_issues(evidence, invoice.document_type)
        + label_issues(evidence, document)
        + title_issues(invoice.document_type, document)
        + reverse_charge_text_issues(invoice.reverse_charge, document)
        + unread_mentions(invoice, document)
        + currency_issues(invoice.currency, document)
    )


def _structured(
    source: str,
    path: Path,
    xml: bytes,
    *,
    loader: Loader,
    context: RuleContext,
    timings: dict[str, float],
) -> Result:
    """Facture électronique : le XML fait foi, aucun appel au LLM. Pour un PDF Factur-X, le texte
    visible est lu aussi (couche texte ou OCR) et comparé au XML."""
    try:
        einvoice = read_einvoice(xml)
    except EInvoiceError as exc:
        return Result(source, "failed", timings=timings, error=str(exc))
    issues = document_type_issues(einvoice.type_code, einvoice.invoice)
    if path.suffix.lower() == ".xml":
        document = OcrDocument(source=source, kind="xml", pages=())
    else:
        try:
            document = loader(path)
        except (OSError, ValueError, RuntimeError):
            document = OcrDocument(source=source, kind="xml", pages=())
        issues += (
            hidden_text_issues(document)
            + text_layer_mismatch_issues(document)
            + on_each_reading(
                document, lambda page: xml_visible_issues(einvoice.invoice, page.text)
            )
            + on_each_reading(
                document, lambda page: title_issues(einvoice.invoice.document_type, page)
            )
            + (
                on_each_reading(document, lambda page: correction_mentions(einvoice.invoice, page))
                if not any(i.code == "correction_unread" for i in issues)
                else []
            )
            + on_each_reading(
                document, lambda page: currency_issues(einvoice.invoice.currency, page)
            )
        )
    issues += validate(einvoice.invoice, context)
    decision = decide(issues)
    return Result(
        source=source,
        status=decision.status,
        raw=einvoice.raw,
        invoice=einvoice.invoice,
        issues=issues,
        document=document,
        timings=timings,
        structured=f"xml:{einvoice.flavor}/{einvoice.level}",
    )
