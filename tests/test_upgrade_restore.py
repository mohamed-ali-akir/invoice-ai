"""Mise à jour et restauration (GRILLE.md, D2)."""

from __future__ import annotations

import shutil
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.cli import main
from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.models import RawInvoice
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.storage import db as db_module
from invoice_ai.storage.db import MIGRATIONS, Store
from invoice_ai.synth.model import SynthInvoice
from invoice_ai.synth.raw import oracle_raw
from invoice_ai.worker import Worker
from tests.test_api import REF, invoice  # noqa: F401  (fixture pytest)
from tests.test_storage import save, upload


@pytest.mark.grille("D2", "sauvegarde_avant_migration")
def test_database_is_saved_before_a_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Base créée par la version précédente du logiciel (sans la dernière migration).
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:-1])
    store = Store(tmp_path / "invoice-ai.sqlite3")
    old = sqlite3.connect(store.path)
    old.execute(
        "INSERT INTO documents (filename, path, sha256, status, created_at, updated_at)"
        " VALUES ('a.pdf', 'a.pdf', 'x', 'queued', '2026-01-01', '2026-01-01')"
    )
    old.commit()
    old.close()
    Store(store.path)
    assert not (tmp_path / "sauvegardes-migration").exists(), "base à jour : aucune copie"
    monkeypatch.undo()

    Store(store.path)
    (copy,) = (tmp_path / "sauvegardes-migration").iterdir()
    assert f"avant-v{len(MIGRATIONS) - 1}" in copy.name
    with sqlite3.connect(copy) as saved:
        assert saved.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) - 1
        assert saved.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
    # Une base neuve (version 0) n'a rien à sauvegarder.
    Store(tmp_path / "neuve" / "invoice-ai.sqlite3")
    assert not (tmp_path / "neuve" / "sauvegardes-migration").exists()


@pytest.mark.grille("D2", "restauration")
def test_backup_wipe_restore_finds_the_invoices_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "data"
    store = Store(data / "invoice-ai.sqlite3")
    doc_id = upload(data, store, b"facture", "a.pdf")
    save(store, doc_id, "Durand SAS", "F-1", "needs_review")
    stored_file = Path(store.get(doc_id).path)  # type: ignore[union-attr]
    saves = tmp_path / "saves"
    assert main(["backup", "--data", str(data), "--out", str(saves)]) == 0
    (save_dir,) = saves.iterdir()

    shutil.rmtree(data)
    assert main(["restore", "--from", str(save_dir), "--data", str(data)]) == 0
    restored = Store(data / "invoice-ai.sqlite3")
    row = restored.get(doc_id)
    assert row is not None and row.filename == "a.pdf" and row.status == "needs_review"
    extraction = restored.extraction(doc_id)
    assert extraction is not None and extraction.invoice.invoice_number == "F-1"
    assert (data / "files" / stored_file.name).read_bytes() == b"facture"
    assert restored.verify_audit_log().ok
    assert "restauré" in capsys.readouterr().out

    # Une base présente n'est jamais écrasée sans le demander ; avec --replace, elle est d'abord
    # mise de côté.
    assert main(["restore", "--from", str(save_dir), "--data", str(data)]) == 1
    assert main(["restore", "--from", str(save_dir), "--data", str(data), "--replace"]) == 0
    assert list((data / "avant-restauration").glob("*.sqlite3"))
    assert main(["restore", "--from", str(tmp_path / "rien"), "--data", str(data)]) == 1


class SlowExtractor:
    def __init__(self, raw: RawInvoice) -> None:
        self.raw = raw
        self.started = threading.Event()

    def extract(self, doc: OcrDocument) -> RawInvoice:
        self.started.set()
        time.sleep(1.0)
        return self.raw


@pytest.mark.grille("D2", "arret_progressif")
def test_shutdown_lets_the_current_document_finish(
    tmp_path: Path,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    inv, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    extractor = SlowExtractor(oracle_raw(inv))
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=extractor,
        model="fake",
        today=lambda: REF,
    )
    config = AppConfig(
        store=store,
        files_dir=tmp_path / "files",
        worker=worker,
        background_workers=1,
        today=lambda: REF,
        allowed_hosts=("testserver",),
    )
    store.add_user("alice", "mot-de-passe-assez-long", "approver")
    with TestClient(create_app(config)) as client:
        form = {"username": "alice", "password": "mot-de-passe-assez-long"}
        client.post("/login", data=form, follow_redirects=False)
        with path.open("rb") as f:
            doc_id = client.post("/api/documents", files=[("files", ("f.pdf", f))]).json()[0]["id"]
        assert extractor.started.wait(20), "le travailleur n'a pas pris le document"
    # Sortie du bloc = arrêt du service : il attend la fin du document en cours.
    row = store.get(doc_id)
    assert row is not None and row.status not in ("queued", "processing"), row.status
