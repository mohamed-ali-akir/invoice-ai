"""RGPD (GRILLE.md, C3) : rétention et purge, suppression sur demande, journal sans données."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from invoice_ai.cli import configure_logging, main
from invoice_ai.extraction.extractor import LlmExtractor
from invoice_ai.extraction.ollama import OllamaClient
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.retention import ErasureRefused, RetentionPolicy, erase_on_request, purge
from invoice_ai.storage.db import Store
from invoice_ai.synth.model import SynthInvoice
from invoice_ai.synth.raw import oracle_raw
from invoice_ai.worker import Worker
from tests.test_api import REF, FixedExtractor, invoice  # noqa: F401  (fixture)


def processed_store(tmp_path: Path, inv: SynthInvoice, path: Path) -> tuple[Store, int, Path]:
    store = Store(tmp_path / "data" / "invoice-ai.sqlite3")
    files = tmp_path / "data" / "files"
    row, _ = store.add_document(path, files)
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=FixedExtractor(oracle_raw(inv)),
        model="fake",
        today=lambda: REF,
    )
    assert worker.process_one()
    approve(store, row.id)
    return store, row.id, files


def approve(store: Store, document_id: int) -> None:
    with store.connect() as db:
        db.execute("UPDATE documents SET status = 'approved' WHERE id = ?", (document_id,))


def age(store: Store, document_id: int, days: int) -> None:
    """Recule les dates du document de `days` jours (horloge simulée)."""
    then = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    with store.connect() as db:
        db.execute(
            "UPDATE documents SET created_at = ?, updated_at = ? WHERE id = ?",
            (then, then, document_id),
        )


@pytest.mark.grille("C3", "retention_purge")
def test_work_data_is_purged_after_the_retention_but_the_accounting_record_is_kept(
    tmp_path: Path,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    inv, path = invoice
    store, doc_id, files = processed_store(tmp_path, inv, path)
    policy = RetentionPolicy(work_days=90, legal_years=10)
    stored_file = Path(store.get(doc_id).path)  # type: ignore[union-attr]
    assert list(files.glob(f"{doc_id}-p*.jpg"))

    # Avant l'échéance : rien ne bouge.
    age(store, doc_id, 89)
    assert purge(store, files, policy, datetime.now(UTC)).work == []
    assert store.extraction(doc_id).ocr_text  # type: ignore[union-attr]

    # Après 90 jours : texte OCR, images, sortie brute et boîtes des mots effacés ; la facture
    # structurée (pièce comptable) et son fichier restent.
    age(store, doc_id, 91)
    report = purge(store, files, policy, datetime.now(UTC))
    assert report.work == [doc_id] and report.erased == []
    kept = store.extraction(doc_id)
    assert kept is not None
    assert kept.ocr_text == "" and kept.evidence == {} and kept.pages == []
    assert kept.raw.invoice_number is None
    assert kept.invoice.invoice_number == inv.invoice_number
    assert not list(files.glob(f"{doc_id}-p*.jpg"))
    assert stored_file.exists()
    assert "work_data_purged" in [e["action"] for e in store.events(doc_id)]
    assert purge(store, files, policy, datetime.now(UTC)).work == [], "rien à refaire"

    # Au terme de la conservation légale (10 ans) : fichier et extraction effacés, trace gardée.
    age(store, doc_id, 3650)
    assert purge(store, files, policy, datetime.now(UTC)).erased == [], "moins de dix ans"
    age(store, doc_id, 3654)
    report = purge(store, files, policy, datetime.now(UTC))
    assert report.erased == [doc_id]
    assert not stored_file.exists()
    assert store.extraction(doc_id) is None
    row = store.get(doc_id)
    assert row is not None and row.filename == "(effacé)" and row.path == ""
    assert "erased" in [e["action"] for e in store.events(doc_id)]
    assert store.verify_audit_log().ok


@pytest.mark.grille("C3", "suppression_demande")
def test_erasure_on_request_removes_everything_unless_the_invoice_was_exported(
    tmp_path: Path,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    inv, path = invoice
    store, doc_id, files = processed_store(tmp_path, inv, path)
    stored_file = Path(store.get(doc_id).path)  # type: ignore[union-attr]

    with pytest.raises(ErasureRefused, match="motif"):
        erase_on_request(store, files, doc_id, reason=" ", by="alice")
    erase_on_request(store, files, doc_id, reason="document envoyé par erreur", by="alice")
    assert not stored_file.exists() and not list(files.glob(f"{doc_id}-p*.jpg"))
    assert store.extraction(doc_id) is None
    (event,) = [e for e in store.events(doc_id) if e["action"] == "erased"]
    assert "alice" in event["detail"] and "document envoyé par erreur" in event["detail"]
    with store.connect() as db:
        text = "\n".join(str(tuple(r)) for r in db.execute("SELECT * FROM documents"))
    assert inv.vendor.name not in text and inv.invoice_number not in text
    # Le même fichier peut être redéposé : l'empreinte a été libérée.
    _, new = store.add_document(path, files)
    assert new

    # Une facture exportée en comptabilité est une pièce à conserver : refus.
    exported, _ = store.add_document(_copy(path, tmp_path), files)
    approve(store, exported.id)
    store.record_export([exported.id], "fec")
    with pytest.raises(ErasureRefused, match="exportée"):
        erase_on_request(store, files, exported.id, reason="demande", by="alice")

    data = str(files.parent)
    assert main(["erase", str(exported.id), "--motif", "x", "--par", "a", "--data", data]) == 1
    assert "exportée" in capsys.readouterr().err
    assert main(["purge", "--data", data]) == 0
    assert "purge" in capsys.readouterr().out


def _copy(path: Path, tmp_path: Path) -> Path:
    other = tmp_path / "autre.pdf"
    other.write_bytes(path.read_bytes() + b"\n% autre")
    return other


@pytest.mark.grille("C3", "journal_sans_donnees")
def test_the_log_holds_no_invoice_value_nor_llm_response(
    tmp_path: Path,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inv, path = invoice
    log_file = tmp_path / "invoice-ai.log"
    configure_logging(log_file)
    logging.getLogger().setLevel(logging.DEBUG)
    try:
        store, _, files = processed_store(tmp_path, inv, path)

        # Le modèle renvoie du texte de facture illisible, puis une erreur qui le recopie.
        leak = f"{inv.vendor.name} {inv.invoice_number} {inv.vendor.iban}"
        replies = iter(
            [
                httpx.Response(200, json={"message": {"content": leak}}),
                httpx.Response(500, json={"error": f"modèle planté sur : {leak}"}),
            ]
        )
        monkeypatch.setattr(httpx, "post", lambda *a, **k: next(replies))
        for _ in range(2):
            worker = Worker(
                store=store,
                loader=load_document_with_images,
                extractor=LlmExtractor(client=OllamaClient(base_url="http://localhost:1")),
                model="m",
                today=lambda: REF,
            )
            store.add_document(_copy(path, tmp_path), files)
            worker.process_one()

        # Une exception inattendue dont le message contient des données de la facture.
        class Boom:
            def extract(self, doc: object) -> object:
                raise ValueError(f"valeur inattendue : {leak}")

        bad = tmp_path / "boom.pdf"
        bad.write_bytes(path.read_bytes() + b"\n% boom")
        store.add_document(bad, files)
        Worker(
            store=store,
            loader=load_document_with_images,
            extractor=Boom(),  # type: ignore[arg-type]
            model="m",
            today=lambda: REF,
        ).process_one()
    finally:
        for handler in logging.getLogger().handlers:
            handler.close()
        logging.getLogger().handlers.clear()

    text = log_file.read_text(encoding="utf-8")
    assert "document" in text, "le journal a bien été écrit"
    values = [inv.vendor.name, inv.invoice_number, inv.vendor.iban, inv.customer.name]
    values += [format(inv.total, "f"), format(inv.total, "f").replace(".", ",")]
    for value in values:
        if value:
            assert value not in text, value
    with store.connect() as db:
        rows = db.execute("SELECT error FROM documents WHERE error NOT LIKE '%ValueError%'")
        errors = " ".join(str(r[0]) for r in rows)
    assert "Ollama a répondu 500" in errors, errors
    assert inv.vendor.iban not in errors and inv.invoice_number not in errors
