"""Supervision (GRILLE.md, D3) : /metrics par jeton, /health en cache, alerte par webhook."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from invoice_ai.alerts import AlertMonitor
from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.storage.db import Store
from invoice_ai.worker import Worker
from tests.helpers import OracleExtractor
from tests.test_storage import save, upload

TOKEN = "jeton-de-supervision-assez-long"


def make_client(tmp_path: Path, **config: object) -> tuple[TestClient, Store]:
    store = Store(tmp_path / "db.sqlite3")
    worker = Worker(
        store=store, loader=load_document_with_images, extractor=OracleExtractor(), model="fake"
    )
    app_config = AppConfig(
        store=store,
        files_dir=tmp_path / "files",
        worker=worker,
        background_workers=0,
        allowed_hosts=("testserver",),
        **config,  # type: ignore[arg-type]
    )
    return TestClient(create_app(app_config)), store


@pytest.mark.grille("D3", "metrics_jeton")
def test_metrics_report_queue_failures_and_step_durations_behind_a_token(tmp_path: Path) -> None:
    client, store = make_client(tmp_path, metrics_token=TOKEN)
    done = upload(tmp_path, store, b"a", "a.pdf")
    save(store, done, "Durand SAS", "F-1", "needs_review")  # timings : ocr 0,1 s
    upload(tmp_path, store, b"b", "b.pdf")
    failed = upload(tmp_path, store, b"c", "c.pdf")
    store.mark_failed(failed, "panne")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer faux"}).status_code == 401
    body = client.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"}).text
    assert 'invoice_ai_documents{status="queued"} 1' in body
    assert 'invoice_ai_documents{status="failed"} 1' in body
    assert 'invoice_ai_documents{status="needs_review"} 1' in body
    assert 'invoice_ai_step_seconds_avg{step="ocr"} 0.100' in body
    assert "Durand" not in body and "F-1" not in body


@pytest.mark.grille("D3", "health_cache")
def test_health_is_cached_for_a_few_seconds(tmp_path: Path) -> None:
    calls: list[int] = []
    clock = [1000.0]

    def model_available() -> bool:
        calls.append(1)
        return True

    client, _ = make_client(
        tmp_path, model_available=model_available, clock=lambda: clock[0], health_ttl=5.0
    )
    for _ in range(20):
        assert client.get("/health").status_code == 200
    assert len(calls) == 1, "une rafale de sondes ne relance pas le modèle à chaque fois"
    clock[0] += 4.9
    client.get("/health")
    assert len(calls) == 1
    clock[0] += 0.2
    client.get("/health")
    assert len(calls) == 2


class FakeWebhook:
    def __init__(self, status: int = 200) -> None:
        self.received: list[dict[str, object]] = []
        self.status = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://alertes.example/hook")
        self.received.append(json.loads(request.content))
        return httpx.Response(self.status)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


@pytest.mark.grille("D3", "alerte_webhook")
def test_webhook_alerts_on_queue_growth_and_model_outage_once_then_recovery(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "db.sqlite3")
    hook = FakeWebhook()
    model_up = [True]
    monitor = AlertMonitor(
        store=store,
        url="https://alertes.example/hook",
        model_available=lambda: model_up[0],
        queue_threshold=3,
        http=hook.client(),
    )
    monitor.check()
    assert hook.received == [], "tout va bien : aucune alerte"

    for n in range(4):
        upload(tmp_path, store, f"doc {n}".encode(), f"{n}.pdf")
    monitor.check()
    monitor.check()
    assert [a["alerte"] for a in hook.received] == ["file_longue"], "une seule alerte par incident"
    assert hook.received[0]["file"] == 4 and hook.received[0]["seuil"] == 3

    model_up[0] = False
    monitor.check()
    assert [a["alerte"] for a in hook.received] == ["file_longue", "modele_indisponible"]

    model_up[0] = True
    with store.connect() as db:
        db.execute("UPDATE documents SET status = 'approved'")
    monitor.check()
    kinds = [(a["alerte"], a["etat"]) for a in hook.received[2:]]
    assert sorted(kinds) == [("file_longue", "retabli"), ("modele_indisponible", "retabli")]
    assert all("Durand" not in json.dumps(a) for a in hook.received)

    # Un webhook en panne ne fait pas tomber la surveillance ; l'alerte est retentée.
    broken = FakeWebhook(status=500)
    failing = AlertMonitor(
        store=store,
        url="https://alertes.example/hook",
        model_available=lambda: False,
        http=broken.client(),
    )
    failing.check()
    failing.check()
    assert len(broken.received) == 2
