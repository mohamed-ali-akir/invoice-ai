"""Banc B4 : un gros scan qui dépasse toujours le délai ne doit ni tourner sans fin ni affamer la file.

Horloge simulée, aucun sommeil réel : 3 gros scans (délai de 180 s dépassé à chaque essai) déposés
d'abord, puis 20 factures normales (20 s d'extraction) arrivées sur 2 heures. Relecture de #61 :
avant correctif, un délai dépassé ne consommait pas de tentative, les gros scans restaient en file
pour toujours et les factures normales n'étaient jamais traitées.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.models import RawInvoice
from invoice_ai.extraction.extractor import LlmExtractor
from invoice_ai.extraction.ollama import OllamaClient
from invoice_ai.extraction.port import ModelTimeout, ModelUnavailable
from invoice_ai.ocr.loader import LoadedDocument
from invoice_ai.storage.db import MAX_ATTEMPTS, Store
from invoice_ai.worker import Worker

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
TIMEOUT = 180.0
EXTRACTION = 20.0
HORIZON = timedelta(hours=2)
NORMAL = 20
BIG = 3


@dataclass
class Sim:
    now: datetime = T0
    busy_on_big: float = 0.0
    calls: list[tuple[datetime, str]] = field(default_factory=list)

    def clock(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def loader(path: Path) -> LoadedDocument:
    name = path.read_text(encoding="utf-8")
    word = OcrWord(name, 1.0, BBox(0, 0, 10, 10), 1)
    return LoadedDocument(OcrDocument(name, "image", (OcrPage(1, 100, 100, (word,)),)), ())


@dataclass
class SlowOnBigScans:
    sim: Sim

    def extract(self, document: OcrDocument) -> RawInvoice:
        self.sim.calls.append((self.sim.now, document.source))
        if document.source.startswith("BIG"):
            self.sim.advance(TIMEOUT)
            self.sim.busy_on_big += TIMEOUT
            raise ModelTimeout(f"Ollama : délai de {TIMEOUT:g} s dépassé")
        self.sim.advance(EXTRACTION)
        return RawInvoice(invoice_number="F1")


def add(store: Store, folder: Path, name: str) -> int:
    path = folder / f"{name}.txt"
    path.write_text(name, encoding="utf-8")
    row, _ = store.add_document(path, folder / "files")
    return row.id


@pytest.mark.grille("B4", "injoignable_sans_tentative")
def test_slow_big_scans_fail_and_do_not_starve_the_queue(tmp_path: Path) -> None:
    sim = Sim()
    store = Store(tmp_path / "db.sqlite3")
    big = [add(store, tmp_path, f"BIG{i}") for i in range(BIG)]
    worker = Worker(
        store=store,
        loader=loader,
        extractor=SlowOnBigScans(sim),
        model="m",
        clock=sim.clock,
        model_available=lambda: True,  # le modèle répond : c'est le document qui est trop lent
    )
    arrivals = {i: T0 + HORIZON * i / NORMAL for i in range(NORMAL)}
    normal: list[int] = []
    while sim.now < T0 + HORIZON:
        for i, at in list(arrivals.items()):
            if sim.now >= at:
                normal.append(add(store, tmp_path, f"GOOD{i}"))
                del arrivals[i]
        if not worker.process_one():
            sim.advance(1)

    rows = {doc_id: store.get(doc_id) for doc_id in big + normal}
    processed = [
        d for d in normal if (r := rows[d]) is not None and r.status not in ("queued", "failed")
    ]
    big_tries = sum(1 for _, source in sim.calls if source.startswith("BIG"))
    share = sim.busy_on_big / HORIZON.total_seconds()
    print(f"banc famine : normales {len(processed)}/{NORMAL}, essais gros scans {big_tries}, "
          f"occupation gros scans {share:.0%}")  # fmt: skip
    assert len(processed) == NORMAL, (len(processed), big_tries, f"{share:.0%}")
    for doc_id in big:
        row = rows[doc_id]
        assert row is not None and row.status == "failed" and row.attempts == MAX_ATTEMPTS, row
    assert big_tries == BIG * MAX_ATTEMPTS
    assert sim.busy_on_big <= BIG * MAX_ATTEMPTS * TIMEOUT
    assert share < 0.25


@dataclass
class Unreachable:
    sim: Sim

    def extract(self, document: OcrDocument) -> RawInvoice:
        self.sim.calls.append((self.sim.now, document.source))
        raise ModelUnavailable("Ollama injoignable : connexion refusée")


@pytest.mark.grille("B4", "attente_croissante")
def test_real_outage_keeps_attempts_and_waits_up_to_the_cap(tmp_path: Path) -> None:
    """File vide sauf un document, modèle arrêté pendant 2 heures : aucune tentative consommée,
    attente qui monte jusqu'au plafond de 300 s (réglages par défaut du travailleur)."""
    sim = Sim()
    store = Store(tmp_path / "db.sqlite3")
    doc_id = add(store, tmp_path, "GOOD")
    worker = Worker(
        store=store, loader=loader, extractor=Unreachable(sim), model="m", clock=sim.clock
    )
    while sim.now < T0 + HORIZON:
        if not worker.process_one():
            sim.advance(1)
    gaps = [(b - a).total_seconds() for (a, _), (b, _) in zip(sim.calls, sim.calls[1:])]  # noqa: B905
    assert gaps[:6] == [10.0, 20.0, 40.0, 80.0, 160.0, 300.0], gaps
    assert set(gaps[5:]) == {300.0}
    row = store.get(doc_id)
    assert row is not None and row.status == "queued" and row.attempts == 0


OUTAGE = timedelta(minutes=30)
GOOD_JSON = RawInvoice(invoice_number="F1").model_dump_json()


@pytest.mark.grille("B4", "injoignable_sans_tentative")
def test_network_outage_by_timeouts_consumes_no_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2e relecture de #61 : panne réseau de 30 min, d'abord par `ConnectTimeout` (hôte muet),
    puis par `ReadTimeout` avec un modèle qui ne répond plus à la sonde. Le vrai client Ollama
    passe par un faux transport httpx. Aucune facture saine ne doit perdre de tentative."""
    sim = Sim()

    def handler(request: httpx.Request) -> httpx.Response:
        elapsed = sim.now - T0
        if elapsed < OUTAGE / 2:
            raise httpx.ConnectTimeout("hôte muet", request=request)
        if elapsed < OUTAGE:
            sim.advance(3 if request.url.path == "/api/tags" else TIMEOUT)
            raise httpx.ReadTimeout("modèle muet", request=request)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})
        sim.advance(EXTRACTION)
        return httpx.Response(200, json={"message": {"content": GOOD_JSON}})

    def via(method: str) -> Any:
        def send(url: str, **kwargs: Any) -> httpx.Response:
            kwargs.pop("timeout", None)
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                return client.request(method, url, **kwargs)

        return send

    monkeypatch.setattr(httpx, "post", via("POST"))
    monkeypatch.setattr(httpx, "get", via("GET"))
    store = Store(tmp_path / "db.sqlite3")
    docs = [add(store, tmp_path, f"GOOD{i}") for i in range(3)]
    client = OllamaClient(base_url="http://localhost:11434", model="qwen2.5:7b")
    worker = Worker(
        store=store,
        loader=loader,
        extractor=LlmExtractor(client=client),
        model="qwen2.5:7b",
        clock=sim.clock,
    )
    max_attempts_during_outage = 0
    while sim.now < T0 + HORIZON:
        if not worker.process_one():
            sim.advance(1)
        if sim.now < T0 + OUTAGE:
            attempts = [r.attempts for d in docs if (r := store.get(d)) and r.status == "queued"]
            max_attempts_during_outage = max([max_attempts_during_outage, *attempts])
    rows = [store.get(d) for d in docs]
    failed = sum(1 for r in rows if r is not None and r.status == "failed")
    print(f"banc panne réseau : échecs {failed}/3, tentatives consommées pendant la panne "
          f"{max_attempts_during_outage}")  # fmt: skip
    assert failed == 0, rows
    assert max_attempts_during_outage == 0
    assert all(r is not None and r.status not in ("queued", "failed") for r in rows), rows
