"""Démarrage du service (GRILLE.md, D1) : configuration et dépendances vérifiées avec un message
clair ; sans modèle, le service démarre en mode dégradé et `/health` dit pourquoi."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from invoice_ai import cli
from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.doctor import startup_report
from invoice_ai.extraction.ollama import OllamaClient
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.storage.db import Store
from invoice_ai.worker import Worker
from tests.helpers import OracleExtractor
from tests.test_doctor import healthy


def serve_with(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **changes: Any
) -> tuple[int, list[str]]:
    env = healthy(tmp_path, **changes)
    monkeypatch.setattr(cli, "doctor_environment", lambda args: env)
    started: list[str] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append("uvicorn"))
    monkeypatch.setattr(OllamaClient, "is_available", lambda self: True)
    code = cli.main(["serve", "--data", str(env.data)])
    return code, started


@pytest.mark.grille("D1", "verif_demarrage")
def test_startup_refuses_a_broken_install_with_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_tesseract(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(cmd[0])

    code, started = serve_with(monkeypatch, tmp_path / "a", run=no_tesseract)
    err = capsys.readouterr().err
    assert code == 1 and started == []
    assert "tesseract" in err and "BLOQUANT" in err and "refusé" in err

    # Sans modèle : le service démarre quand même (mode dégradé), en le disant.
    def no_model(url: str, **_: Any) -> httpx.Response:
        return httpx.Response(200, json={"models": []})

    code, started = serve_with(monkeypatch, tmp_path / "b", http_get=no_model)
    err = capsys.readouterr().err
    assert code == 0 and started == ["uvicorn"]
    assert "qwen2.5:7b absent" in err and "attention" in err

    code, started = serve_with(monkeypatch, tmp_path / "c")
    assert code == 0 and started == ["uvicorn"]


def test_only_the_model_and_ollama_may_be_missing_at_startup(tmp_path: Path) -> None:
    def down(url: str, **_: Any) -> httpx.Response:
        raise httpx.ConnectError("refusé")

    report = startup_report(healthy(tmp_path, http_get=down))
    assert report.ok
    assert {c.name for c in report.checks if not c.ok} == {"ollama", "modele"}
    assert all(not c.blocking for c in report.checks if c.name in ("ollama", "modele"))


def test_health_says_the_model_is_missing(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite3")
    worker = Worker(
        store=store, loader=load_document_with_images, extractor=OracleExtractor(), model="m"
    )
    config = AppConfig(
        store=store,
        files_dir=tmp_path / "files",
        worker=worker,
        background_workers=0,
        allowed_hosts=("testserver",),
        model_available=lambda: False,
        model_status=lambda: "modèle absent : ollama pull m",
    )
    response = TestClient(create_app(config)).get("/health")
    assert response.status_code == 503
    assert response.json()["detail"] == "modèle absent : ollama pull m"


def test_ollama_client_tells_why_the_model_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OllamaClient(base_url="http://localhost:11434", model="qwen2.5:7b")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json={"models": []}))
    assert client.status() == "modèle absent : ollama pull qwen2.5:7b"
    ok = httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})
    monkeypatch.setattr(httpx, "get", lambda *a, **k: ok)
    assert client.status() == "ok"

    def down(*a: Any, **k: Any) -> httpx.Response:
        raise httpx.ConnectError("x")

    monkeypatch.setattr(httpx, "get", down)
    assert client.status() == "Ollama injoignable à http://localhost:11434"
