"""Travailleur de file : réclame les documents `queued`, les traite, enregistre le résultat."""

from __future__ import annotations

import logging
import re
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from invoice_ai.domain.approval import level_flags
from invoice_ai.domain.circuit import ApprovalLevels, Company, required_approvals
from invoice_ai.domain.document import OcrDocument
from invoice_ai.extraction.extractor import Extractor
from invoice_ai.ocr.loader import LoadedDocument
from invoice_ai.pipeline import process_document
from invoice_ai.storage.db import Store

log = logging.getLogger(__name__)


def local_today() -> date:
    return datetime.now().astimezone().date()


def page_image_path(files_dir: Path, document_id: int, page: int) -> Path:
    """Image de la page telle que vue par l'OCR (même repère que les boîtes des mots)."""
    return files_dir / f"{document_id}-p{page}.jpg"


BEARER = re.compile(r"(?i)\b(bearer|api[-_ ]?key|authorization)\b(\s*[:=]?\s*)\S+")


def redact_secrets(text: str) -> str:
    """Message d'erreur gardé pour le diagnostic (« disque plein »), sans le jeton d'un en-tête
    d'autorisation qu'une exception d'encodage ou de transport peut recopier."""
    return BEARER.sub(r"\1\2***", text)


@dataclass
class Worker:
    store: Store
    loader: Callable[[Path], LoadedDocument]
    extractor: Extractor
    model: str
    today: Callable[[], date] = local_today
    auto_approve_max: Decimal | None = None
    """Total au-delà duquel une facture n'est jamais approuvée sans humain."""
    approval_levels: ApprovalLevels = ()
    """Seuils de montant à plusieurs approbateurs distincts (`5000:2,20000:3`)."""
    company: Company | None = None
    """Entreprise destinataire imposée (variables d'environnement) ; sinon celle de la base."""
    retry_delay: float = 10.0
    """Secondes (× tentative) avant qu'un document repris après une panne du modèle repasse."""
    stop: threading.Event = field(default_factory=threading.Event)

    def process_one(self) -> bool:
        """Traite un document s'il y en a un en file. Renvoie False si la file est vide."""
        row = self.store.claim_next()
        if row is None:
            return False
        document_id = row.id
        loaded: list[LoadedDocument] = []

        def load(path: Path) -> OcrDocument:
            loaded.append(self.loader(path))
            return loaded[0].document

        try:
            context = self.store.rule_context(
                document_id,
                self.today(),
                self.auto_approve_max,
                approval_levels=self.approval_levels,
                company=self.company,
            )
            result = process_document(
                Path(row.path), loader=load, extractor=self.extractor, context=context
            )
            if result.retryable:
                status = self.store.retry_or_fail(
                    document_id,
                    result.error or "panne passagère",
                    delay=timedelta(seconds=self.retry_delay * row.attempts),
                )
            elif result.status == "failed" or result.raw is None or result.invoice is None:
                self.store.mark_failed(document_id, result.error or "échec sans message")
                status = "failed"
            else:
                assert result.document is not None
                for number, image in enumerate(loaded[0].images if loaded else (), start=1):
                    target = page_image_path(Path(row.path).parent, document_id, number)
                    image.convert("RGB").save(target, quality=85)
                status = self.store.save_result(
                    document_id,
                    status=result.status,
                    raw=result.raw,
                    invoice=result.invoice,
                    issues=result.issues,
                    evidence=result.evidence,
                    confidence=result.field_confidence(),
                    document=result.document,
                    timings=result.timings,
                    model=result.structured or self.model,
                    extra_flags=level_flags(
                        required_approvals(result.invoice.total, self.approval_levels)
                    ),
                )
        except Exception as exc:  # un bug ne doit pas tuer le travailleur ni bloquer la file
            # Journal : type et pile d'appels seulement ; le message d'une exception peut
            # recopier des valeurs de la facture. La base le garde, purgé avec le travail.
            stack = "".join(traceback.format_tb(exc.__traceback__))
            log.error(
                "document %s : erreur inattendue %s\n%s", document_id, type(exc).__name__, stack
            )
            detail = f"{type(exc).__name__} : {redact_secrets(str(exc))[:200]}"
            self.store.mark_failed(document_id, f"erreur inattendue : {detail}")
            return True
        log.info("document %s : %s", document_id, status)
        return True

    def run(self, poll_seconds: float = 1.0) -> None:
        """Boucle jusqu'à l'arrêt. Une panne de la base (verrou, disque) est journalisée et
        retentée : le document en cours reste `processing` et repartira au prochain démarrage."""
        while not self.stop.is_set():
            try:
                busy = self.process_one()
            except Exception:
                log.exception("travailleur : erreur de la base, nouvel essai")
                busy = False
            if not busy:
                self.stop.wait(poll_seconds)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="invoice-worker", daemon=True)
        thread.start()
        return thread
