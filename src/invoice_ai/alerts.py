"""Alertes par webhook (O24) : la file qui grossit, le modèle qui ne répond plus.

Une alerte par incident, puis un message « rétabli » quand il cesse : un webhook qui sonne à
chaque contrôle finit ignoré. Le message ne contient aucune donnée de facture, seulement des
compteurs. Un webhook en panne ne fait pas tomber la surveillance : l'alerte est retentée au
contrôle suivant.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from invoice_ai.storage.db import Store

log = logging.getLogger(__name__)

QUEUE_THRESHOLD = 50
CHECK_INTERVAL = 60.0


@dataclass
class AlertMonitor:
    store: Store
    url: str
    model_available: Callable[[], bool] | None = None
    queue_threshold: int = QUEUE_THRESHOLD
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=10))
    active: set[str] = field(default_factory=set)
    """Incidents déjà signalés (et dont le webhook a accusé réception)."""
    stop: threading.Event = field(default_factory=threading.Event)

    def _send(self, kind: str, state: str, details: dict[str, object]) -> bool:
        payload = {
            "service": "invoice-ai",
            "alerte": kind,
            "etat": state,
            "a": datetime.now(UTC).isoformat(timespec="seconds"),
            **details,
        }
        try:
            response = self.http.post(self.url, json=payload)
        except httpx.HTTPError as exc:
            log.warning("webhook d'alerte injoignable (%s)", type(exc).__name__)
            return False
        if response.status_code >= 300:
            log.warning("webhook d'alerte : réponse %s", response.status_code)
            return False
        return True

    def _update(self, kind: str, failing: bool, details: dict[str, object]) -> None:
        if failing and kind not in self.active:
            if self._send(kind, "incident", details):
                self.active.add(kind)
        elif not failing and kind in self.active and self._send(kind, "retabli", details):
            self.active.discard(kind)

    def check(self) -> None:
        queued = self.store.counts().get("queued", 0)
        details: dict[str, object] = {"file": queued, "seuil": self.queue_threshold}
        self._update("file_longue", queued > self.queue_threshold, details)
        if self.model_available is not None:
            self._update("modele_indisponible", not self.model_available(), {})

    def run(self, interval: float = CHECK_INTERVAL) -> None:
        while not self.stop.wait(interval):
            try:
                self.check()
            except Exception:
                log.exception("surveillance : contrôle en échec, nouvel essai")

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="invoice-alerts", daemon=True)
        thread.start()
        return thread
