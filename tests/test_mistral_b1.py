"""Mistral en option (GRILLE.md, B1) : un seul port d'extraction, un adaptateur Mistral désactivé
tant qu'il n'est pas configuré explicitement, et qui le dit.

Faux client Mistral seulement (`httpx.MockTransport`) : aucun appel réseau réel, aucune vraie clé.
Aucun fichier `.env` n'est lu : la configuration passe par l'environnement fourni par le test.
"""

from __future__ import annotations

import builtins
import io
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from invoice_ai import cli
from invoice_ai.doctor import describe, run_doctor, system_environment
from invoice_ai.domain.models import RawInvoice
from invoice_ai.extraction import config as model_config
from invoice_ai.extraction.config import model_client
from invoice_ai.extraction.extractor import LlmExtractor, ollama_schema
from invoice_ai.extraction.mistral import MistralClient
from invoice_ai.extraction.ollama import OllamaClient, OllamaError
from invoice_ai.extraction.port import ModelClient, ModelError, ModelRateLimited, ModelTimeout
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.storage.db import Store
from invoice_ai.synth.model import SynthInvoice
from invoice_ai.worker import Worker
from tests.test_api import invoice  # noqa: F401  (fixture pytest)
from tests.test_doctor import healthy
from tests.test_extraction import doc

KEY = "cle-factice-b1-0123456789abcdef"
"""Fausse clé : ne doit apparaître ni dans un journal, ni dans une erreur, ni en base."""
MISTRAL_ENV = {"INVOICE_AI_EXTRACTOR": "mistral", "INVOICE_AI_MISTRAL_API_KEY": KEY}
SRC = Path(__file__).resolve().parents[1] / "src" / "invoice_ai"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(self: Any, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"réseau réel interdit dans ces tests : {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    for name in ("INVOICE_AI_EXTRACTOR", "INVOICE_AI_MISTRAL_API_KEY", "INVOICE_AI_MISTRAL_MODEL"):
        monkeypatch.delenv(name, raising=False)


def chat_reply(content: str) -> httpx.Response:
    message = {"role": "assistant", "content": content}
    return httpx.Response(
        200, json={"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}
    )


def fake_mistral(handler: Handler) -> MistralClient:
    return MistralClient(api_key=KEY, transport=httpx.MockTransport(handler))


def models_or(handler: Handler) -> Handler:
    """Répond à `/v1/models` (sonde de disponibilité), passe le reste à `handler`."""

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "mistral-small-latest"}]})
        return handler(request)

    return route


@pytest.mark.grille("B1", "port_unique")
def test_one_extraction_port_for_ollama_and_mistral() -> None:
    # Les deux adaptateurs remplissent le même port ; le choix est fait en un seul endroit.
    ollama = model_client({})
    mistral = model_client(MISTRAL_ENV)
    assert isinstance(ollama, OllamaClient) and isinstance(mistral, MistralClient)
    for client in (ollama, mistral):
        assert isinstance(client, ModelClient)
        assert isinstance(LlmExtractor(client=client), LlmExtractor)
    # Les erreurs passagères des deux adaptateurs sont celles du port : la file les gère pareil.
    assert issubclass(OllamaError, ModelError)
    users = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if "MistralClient" in path.read_text(encoding="utf-8")
    }
    assert users == {"extraction/mistral.py", "extraction/config.py"}, users
    pipeline = (SRC / "pipeline.py").read_text(encoding="utf-8")
    assert "ModelError" in pipeline and "OllamaError" not in pipeline


@pytest.mark.grille("B1", "mistral_meme_schema")
def test_mistral_returns_the_same_validated_raw_invoice_as_ollama(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = RawInvoice(invoice_number="F-7", total="120,00 €", currency="€")
    sent: list[httpx.Request] = []

    def mistral(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return chat_reply(expected.model_dump_json())

    ollama_bodies: list[dict[str, Any]] = []

    def ollama_post(url: str, json: dict[str, Any], **_: Any) -> httpx.Response:
        ollama_bodies.append(json)
        return httpx.Response(200, json={"message": {"content": expected.model_dump_json()}})

    monkeypatch.setattr(httpx, "post", ollama_post)
    text = doc("FACTURE F-7\nTotal TTC 120,00 €")
    from_ollama = LlmExtractor(client=OllamaClient(base_url="http://localhost:11434")).extract(text)
    from_mistral = LlmExtractor(client=fake_mistral(mistral)).extract(text)
    assert from_mistral == from_ollama == expected

    request = sent[0]
    assert request.method == "POST" and str(request.url).endswith("/v1/chat/completions")
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["messages"] == ollama_bodies[0]["messages"]
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == ollama_schema()
    assert body["temperature"] == 0

    # Une réponse hors schéma suit la même boucle de correction que pour Ollama.
    replies = ['{"invoice_number": 12, "extra": true}', expected.model_dump_json()]
    extractor = LlmExtractor(client=fake_mistral(lambda r: chat_reply(replies.pop(0))))
    assert extractor.extract(text) == expected and extractor.last_attempts == 2
    with pytest.raises(ModelError):
        fake_mistral(lambda r: httpx.Response(200, json={"choices": []})).chat([], {})


@pytest.mark.grille("B1", "desactive_par_defaut")
def test_mistral_is_off_unless_explicitly_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(model_client({}), OllamaClient)
    # Une clé seule ne suffit pas : il faut aussi choisir Mistral.
    assert isinstance(model_client({"INVOICE_AI_MISTRAL_API_KEY": KEY}), OllamaClient)
    assert isinstance(model_client({"INVOICE_AI_EXTRACTOR": "ollama"}), OllamaClient)
    # Choisir Mistral sans clé, ou un extracteur inconnu : refusé, pas de repli silencieux.
    with pytest.raises(ValueError, match="INVOICE_AI_MISTRAL_API_KEY"):
        model_client({"INVOICE_AI_EXTRACTOR": "mistral"})
    with pytest.raises(ValueError, match="INVOICE_AI_EXTRACTOR"):
        model_client({"INVOICE_AI_EXTRACTOR": "openai", "INVOICE_AI_MISTRAL_API_KEY": KEY})
    # Un fichier .env n'est jamais lu, même dans le dossier courant.
    (tmp_path / ".env").write_text(
        "INVOICE_AI_EXTRACTOR=mistral\nINVOICE_AI_MISTRAL_API_KEY=" + KEY, encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    import os

    assert isinstance(model_client(os.environ), OllamaClient)
    # Le service sans configuration : Ollama, sans avertissement de sortie des données.
    assert OllamaClient.data_notice is None
    assert MistralClient.data_notice and "Mistral" in MistralClient.data_notice
    # La clé n'apparaît pas dans la représentation de l'objet (traces, journaux).
    assert KEY not in repr(model_client(MISTRAL_ENV))


def _serve_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, handler: Handler
) -> tuple[int, FastAPI | None]:
    for name, value in MISTRAL_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("INVOICE_AI_METRICS_TOKEN", "jeton-metriques-de-test")
    real = model_config.model_client
    monkeypatch.setattr(
        model_config,
        "model_client",
        lambda environ: real(environ, transport=httpx.MockTransport(handler)),
    )
    env = healthy(tmp_path, environ=dict(MISTRAL_ENV))
    monkeypatch.setattr(cli, "doctor_environment", lambda args: env)
    apps: list[FastAPI] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: apps.append(app))
    args = ["serve", "--data", str(env.data), "--workers", "0", "--allowed-host", "testserver"]
    code = cli.main(args)
    return code, (apps[0] if apps else None)


@pytest.fixture
def clean_logging() -> Iterator[None]:
    yield
    for handler in logging.getLogger().handlers:
        handler.close()
    logging.getLogger().handlers.clear()


@pytest.mark.grille("B1", "avertissement_sortie")
def test_interface_and_log_say_invoices_leave_for_mistral_and_the_key_never_shows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clean_logging: None,
) -> None:
    code, app = _serve_app(monkeypatch, tmp_path, models_or(lambda r: httpx.Response(500)))
    err = capsys.readouterr().err
    assert code == 0 and app is not None, err
    assert "Mistral" in err and "sortent" in err
    client = TestClient(app)
    page = client.get("/login").text
    assert "Mistral" in page and "sortent" in page
    health = client.get("/health")
    metrics = client.get("/metrics", headers={"Authorization": "Bearer jeton-metriques-de-test"})
    assert health.status_code == 200 and metrics.status_code == 200, (health.text, metrics.text)
    log = (tmp_path / "data" / "invoice-ai.log").read_text(encoding="utf-8")
    assert "Mistral" in log and "sortent" in log
    for text in (err, page, health.text, metrics.text, log):
        assert KEY not in text

    # Sans Mistral : aucun bandeau.
    store = Store(tmp_path / "o" / "db.sqlite3")
    worker = Worker(store=store, loader=load_document_with_images, extractor=None, model="m")  # type: ignore[arg-type]
    from invoice_ai.api.app import AppConfig, create_app

    plain = TestClient(
        create_app(
            AppConfig(
                store=store,
                files_dir=tmp_path / "o" / "f",
                worker=worker,
                background_workers=0,
                allowed_hosts=("testserver",),
            )
        )
    )
    assert "Mistral" not in plain.get("/login").text


@pytest.mark.grille("B1", "doctor_cle_manquante")
def test_doctor_explains_a_missing_key_from_the_given_environment_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Le vrai environnement et un .env du dossier courant contiennent une clé : doctor ne doit
    # voir que l'environnement fourni par le test, vide de clé.
    monkeypatch.setenv("INVOICE_AI_MISTRAL_API_KEY", KEY)
    (tmp_path / ".env").write_text("INVOICE_AI_MISTRAL_API_KEY=" + KEY, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    opened: list[str] = []
    real_open = builtins.open

    def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    asked: list[str] = []

    def get(url: str, **_: Any) -> httpx.Response:
        asked.append(url)
        return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})

    env = healthy(tmp_path / "e", environ={"INVOICE_AI_EXTRACTOR": "mistral"}, http_get=get)
    report = run_doctor(env)
    checks = {c.name: c for c in report.checks}
    assert not report.ok
    assert not checks["mistral"].ok and checks["mistral"].blocking
    detail = checks["mistral"].detail
    assert "INVOICE_AI_MISTRAL_API_KEY" in detail and ".env" in detail, detail
    assert "ollama" not in checks, "Ollama n'est pas vérifié quand Mistral est choisi"
    assert not any("mistral" in url for url in asked), "aucun appel à Mistral sans clé"
    assert not any(Path(name).name == ".env" for name in opened), opened
    assert KEY not in "\n".join(describe(report))

    # Avec la clé : vérifiée auprès de Mistral (faux), et la sortie des données est signalée.
    seen: list[str] = []

    def mistral_get(url: str, headers: dict[str, str] | None = None, **_: Any) -> httpx.Response:
        seen.append((headers or {}).get("Authorization", ""))
        return httpx.Response(200, json={"data": []})

    report = run_doctor(healthy(tmp_path / "f", environ=dict(MISTRAL_ENV), http_get=mistral_get))
    lines = "\n".join(describe(report))
    assert report.ok, lines
    assert seen == [f"Bearer {KEY}"] and KEY not in lines and "Mistral" in lines

    def refused(url: str, **_: Any) -> httpx.Response:
        return httpx.Response(401, json={"message": f"bad key {KEY}"})

    report = run_doctor(healthy(tmp_path / "g", environ=dict(MISTRAL_ENV), http_get=refused))
    checks = {c.name: c for c in report.checks}
    assert "refusée" in checks["mistral"].detail and KEY not in checks["mistral"].detail

    # `invoice-ai doctor` lit l'environnement du processus, jamais un fichier.
    monkeypatch.setenv("INVOICE_AI_EXTRACTOR", "mistral")
    monkeypatch.delenv("INVOICE_AI_MISTRAL_API_KEY")
    system = system_environment(tmp_path / "h")
    assert system.environ.get("INVOICE_AI_EXTRACTOR") == "mistral"
    assert "INVOICE_AI_MISTRAL_API_KEY" not in system.environ


def _ollama_post(reply: httpx.Response | Exception) -> Callable[..., httpx.Response]:
    def post(*_: Any, **__: Any) -> httpx.Response:
        if isinstance(reply, Exception):
            raise reply
        return reply

    return post


FAILURES: list[tuple[str, Callable[[], httpx.Response | Exception], type[ModelError]]] = [
    ("délai", lambda: httpx.ReadTimeout("trop long"), ModelTimeout),
    ("quota", lambda: httpx.Response(429, headers={"Retry-After": "30"}), ModelRateLimited),
    ("panne", lambda: httpx.Response(503, text=f"overloaded {KEY}"), ModelError),
]


@pytest.mark.grille("B1", "pannes_quota")
def test_timeout_quota_and_outage_are_the_same_typed_errors_as_ollama(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    caplog.set_level(logging.INFO)
    for name, make, kind in FAILURES:

        def handler(request: httpx.Request, make: Any = make) -> httpx.Response:
            outcome = make()
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with pytest.raises(kind) as from_mistral:
            fake_mistral(handler).chat([], {})
        monkeypatch.setattr(httpx, "post", _ollama_post(make()))
        with pytest.raises(kind) as from_ollama:
            OllamaClient(base_url="http://localhost:11434").chat([], {})
        assert type(from_mistral.value) is type(from_ollama.value), name
        assert KEY not in str(from_mistral.value), name
        if kind is ModelRateLimited:
            for exc in (from_mistral.value, from_ollama.value):
                assert isinstance(exc, ModelRateLimited) and exc.retry_after == 30.0
                assert "quota" in str(exc) and "30 s" in str(exc)

    # Le travailleur, inchangé, remet le document en file comme pour une panne d'Ollama.
    _, path = invoice
    store = Store(tmp_path / "w" / "db.sqlite3")
    store.add_document(path, tmp_path / "w" / "files")
    quota = models_or(lambda r: httpx.Response(429, headers={"Retry-After": "12"}))
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=LlmExtractor(client=fake_mistral(quota)),
        model="mistral-small-latest",
    )
    assert worker.process_one()
    row = store.documents()[0]
    assert row.status == "queued" and row.error and "quota" in row.error, row

    # Une extraction réussie : la clé n'est ni en base ni au journal.
    good = models_or(lambda r: chat_reply(RawInvoice(invoice_number="F-1").model_dump_json()))
    worker.extractor = LlmExtractor(client=fake_mistral(good))
    store.retry_or_fail(row.id, "rejouer")
    with sqlite3.connect(tmp_path / "w" / "db.sqlite3") as db:
        db.execute("UPDATE documents SET retry_after = NULL")
    assert worker.process_one()
    assert store.documents()[0].status != "queued"
    with sqlite3.connect(tmp_path / "w" / "db.sqlite3") as db:
        dump = "\n".join(db.iterdump())
    assert "F-1" in dump and KEY not in dump
    assert KEY not in caplog.text


# Relecture du diff : une clé non ASCII faisait lever UnicodeEncodeError, dont le repr (avec la clé)
# finissait en base comme message d'échec du document.
ODD_KEY = "clé-SECRETE-b1-0123456789"


@pytest.mark.grille("B1", "pannes_quota")
def test_non_ascii_key_never_leaks() -> None:
    with pytest.raises(ValueError) as refused:
        model_client({"INVOICE_AI_EXTRACTOR": "mistral", "INVOICE_AI_MISTRAL_API_KEY": ODD_KEY})
    assert "SECRETE" not in str(refused.value)
    client = MistralClient(
        api_key=ODD_KEY, transport=httpx.MockTransport(lambda r: chat_reply("{}"))
    )
    with pytest.raises(ModelError) as failed:
        client.chat([], {})
    assert "SECRETE" not in str(failed.value) and "SECRETE" not in repr(failed.value)
    assert "SECRETE" not in client.status()


@pytest.mark.grille("B1", "pannes_quota")
def test_unexpected_worker_error_stores_its_type_not_its_text(
    tmp_path: Path,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    class Leaky:
        def extract(self, document: Any) -> RawInvoice:
            raise RuntimeError("Bearer SECRETE-0123456789")

    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(invoice[1], tmp_path / "files")
    worker = Worker(store=store, loader=load_document_with_images, extractor=Leaky(), model="fake")
    assert worker.process_one()
    stored = store.get(row.id)
    assert stored is not None and stored.status == "failed"
    assert "RuntimeError" in (stored.error or "") and "SECRETE" not in (stored.error or "")


@pytest.mark.grille("B1", "pannes_quota")
@pytest.mark.parametrize("value", ["inf", "Infinity", "nan", "-5", "Wed, 21 Oct 2026 07:28:00 GMT"])
def test_unusable_retry_after_is_ignored(value: str) -> None:
    from invoice_ai.extraction.port import retry_after_seconds

    assert retry_after_seconds(value) is None
