"""Secrets (GRILLE.md, C6) : de faux secrets configurés, le service tourne, puis on les cherche
dans la base, le journal et la sauvegarde."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.cli import main
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.storage.db import Store
from invoice_ai.synth.model import SynthInvoice
from invoice_ai.synth.raw import oracle_raw
from invoice_ai.worker import Worker
from tests.test_api import REF, FixedExtractor, invoice  # noqa: F401  (fixture pytest)

SESSION_KEY = "5e" * 32
SECRETS = {
    "INVOICE_AI_MISTRAL_API_KEY": "mistral-faux-secret-0123456789",
    "INVOICE_AI_IMAP_PASSWORD": "imap-faux-secret-9876543210",
    "INVOICE_AI_METRICS_TOKEN": "metrics-faux-secret-abcdefghij",
}
PASSWORD = "mot-de-passe-faux-secret-alice"


def files_under(folder: Path) -> list[Path]:
    return [p for p in folder.rglob("*") if p.is_file()]


@pytest.mark.grille("C6", "secrets_absents")
def test_configured_secrets_never_reach_database_log_or_backup(
    tmp_path: Path,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    caplog.set_level(logging.DEBUG)
    data = tmp_path / "data"
    data.mkdir()
    key_file = data / "session.key"
    key_file.write_text(SESSION_KEY, encoding="ascii")

    inv, path = invoice
    store = Store(data / "invoice-ai.sqlite3")
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=FixedExtractor(oracle_raw(inv)),
        model="fake",
        today=lambda: REF,
    )
    config = AppConfig(
        store=store,
        files_dir=data / "files",
        worker=worker,
        background_workers=0,
        today=lambda: REF,
        allowed_hosts=("testserver",),
        session_key=key_file,
        metrics_token=SECRETS["INVOICE_AI_METRICS_TOKEN"],
    )
    store.add_user("alice", PASSWORD, "approver")
    with TestClient(create_app(config)) as client:
        assert client.post("/login", data={"username": "alice", "password": "faux"}).status_code
        form = {"username": "alice", "password": PASSWORD}
        assert client.post("/login", data=form, follow_redirects=False).status_code == 303
        with path.open("rb") as f:
            client.post("/api/documents", files=[("files", ("f.pdf", f))])
        assert worker.process_one()
        token = SECRETS["INVOICE_AI_METRICS_TOKEN"]
        assert (
            client.get("/metrics", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        )
        assert (
            client.get("/metrics", headers={"Authorization": "Bearer mauvais"}).status_code == 401
        )
        assert client.post("/logout", follow_redirects=False).status_code == 303
    saves = tmp_path / "saves"
    assert main(["backup", "--data", str(data), "--out", str(saves)]) == 0
    assert main(["audit", "verify", "--data", str(data)]) == 0

    needles = [*SECRETS.values(), SESSION_KEY, PASSWORD]
    logged = caplog.text + "".join(capsys.readouterr())
    stored = [p for p in files_under(data) if p != key_file]
    assert any(p.suffix == ".sqlite3" for p in stored)
    saved = files_under(saves)
    assert saved, "sauvegarde vide : le test ne vérifierait rien"
    for needle in needles:
        assert needle not in logged, f"secret dans le journal : {needle[:12]}…"
        raw = needle.encode()
        for file in stored + saved:
            content = file.read_bytes()
            assert raw not in content, f"secret {needle[:12]}… dans {file.name}"
            assert bytes.fromhex(SESSION_KEY) not in content or needle != SESSION_KEY
    assert not any(p.name == "session.key" for p in saved)
