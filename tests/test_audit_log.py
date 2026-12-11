"""Journal d'audit en ajout seul, chaîné par empreinte (GRILLE.md, C2)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from invoice_ai.cli import main
from invoice_ai.domain.models import Invoice, Party
from invoice_ai.storage.db import Store, audit_hash
from tests.test_storage import save, upload

PASSWORD = "un-mot-de-passe-long"


def reviewed_store(tmp_path: Path) -> tuple[Store, int]:
    """Un document déposé, extrait, corrigé et approuvé : événements, corrections, approbation."""
    store = Store(tmp_path / "invoice-ai.sqlite3")
    store.add_user("alice", PASSWORD, "approver")
    doc_id = upload(tmp_path, store, b"x")
    save(store, doc_id, "Durand SAS", "F-1", "needs_review")
    store.apply_review(
        doc_id,
        invoice=Invoice(invoice_number="F-10", vendor=Party(name="Durand SAS")),
        corrections={"invoice_number": ("F-1", "F-10")},
        issues=[],
        confidence={"invoice_number": 1.0},
        reviewer="alice",
        approve=True,
    )
    return store, doc_id


def raw(store: Store) -> sqlite3.Connection:
    """Accès direct au fichier, comme un attaquant qui a la base : sans les déclencheurs."""
    db = sqlite3.connect(store.path, isolation_level=None)
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
        db.execute(f"DROP TRIGGER {name}")
    return db


@pytest.mark.grille("C2", "ajout_seul")
def test_log_tables_refuse_update_and_delete(tmp_path: Path) -> None:
    store, _ = reviewed_store(tmp_path)
    with store.connect() as db:
        for table in ("audit_log", "events", "corrections"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > 0, table
    for statement in (
        "UPDATE audit_log SET payload = '{}'",
        "DELETE FROM audit_log",
        "UPDATE events SET detail = 'effacé'",
        "DELETE FROM events",
        "UPDATE corrections SET new_value = 'F-99'",
        "DELETE FROM corrections",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="ajout seul"), store.connect() as db:
            db.execute(statement)
    assert store.verify_audit_log().ok


@pytest.mark.grille("C2", "chainage")
def test_each_entry_hashes_the_previous_one(tmp_path: Path) -> None:
    store, doc_id = reviewed_store(tmp_path)
    with store.connect() as db:
        rows = db.execute(
            "SELECT id, payload, prev_hash, hash FROM audit_log ORDER BY id"
        ).fetchall()
    kinds = [json.loads(r["payload"])["table"] for r in rows]
    assert {"events", "corrections", "approvals"} <= set(kinds)
    previous = ""
    for row in rows:
        assert row["prev_hash"] == previous
        expected = hashlib.sha256(f"{previous}\n{row['payload']}".encode()).hexdigest()
        assert row["hash"] == expected
        previous = row["hash"]
    report = store.verify_audit_log()
    assert report.ok and report.entries == len(rows) and report.head == previous
    # Le journal suit la vie du document : dépôt, extraction, correction, approbation.
    payloads = [json.loads(r["payload"]) for r in rows]
    assert any(p.get("new_value") == "F-10" for p in payloads)
    assert any(p.get("action") == "approved_by_human" for p in payloads)
    assert all(p["document_id"] == doc_id for p in payloads)


@pytest.mark.grille("C2", "audit_verify")
def test_verify_detects_modified_deleted_and_inserted_entries(tmp_path: Path) -> None:
    for tamper, expected in (
        (
            "UPDATE audit_log SET payload = replace(payload, 'F-10', 'F-66')",
            "modifiée",
        ),
        ("DELETE FROM audit_log WHERE id = 2", "supprimée"),
        # Entrée forgée, cohérente avec elle-même, accrochée au maillon 2 : la chaîne casse.
        ("INSERT INTO audit_log (id, payload, prev_hash, hash) VALUES (1000, ?, ?, ?)", "insérée"),
        ("UPDATE corrections SET new_value = 'F-66'", "ne correspond plus"),
        ("DELETE FROM events WHERE id = 1", "ne correspond plus"),
        (
            "INSERT INTO events (document_id, action, detail, at) VALUES (1, 'approved', '', 't')",
            "ne correspond plus",
        ),
    ):
        folder = tmp_path / str(abs(hash(tamper)))
        folder.mkdir()
        store, _ = reviewed_store(folder)
        assert store.verify_audit_log().ok
        db = raw(store)
        if "?" in tamper:
            (prev,) = db.execute("SELECT hash FROM audit_log WHERE id = 2").fetchone()
            payload = json.dumps({"table": "approvals", "username": "mallory", "document_id": 1})
            db.execute(tamper, (payload, prev, audit_hash(prev, payload)))
        else:
            db.execute(tamper)
        db.close()
        report = store.verify_audit_log()
        assert not report.ok, tamper
        assert any(expected in p for p in report.problems), (tamper, report.problems)


@pytest.mark.grille("C2", "audit_verify")
def test_audit_verify_command_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store, _ = reviewed_store(tmp_path)
    assert main(["audit", "verify", "--data", str(tmp_path)]) == 0
    head = store.verify_audit_log().head
    assert head in capsys.readouterr().out
    db = raw(store)
    db.execute("UPDATE audit_log SET payload = replace(payload, 'alice', 'mallory')")
    db.close()
    assert main(["audit", "verify", "--data", str(tmp_path)]) == 1
    assert "modifiée" in capsys.readouterr().out


def test_old_events_are_brought_into_the_chain_by_the_migration(tmp_path: Path) -> None:
    store, _ = reviewed_store(tmp_path)
    db = raw(store)
    db.execute("DROP TABLE audit_log")
    db.execute("DROP TABLE exports")
    db.execute("ALTER TABLE documents DROP COLUMN version")  # base en version 4
    # (ni chaîne, ni exports, ni version de révision)
    db.execute("PRAGMA user_version = 4")
    db.close()
    migrated = Store(store.path)
    report = migrated.verify_audit_log()
    with migrated.connect() as db:
        rows = sum(
            db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("events", "corrections", "approvals")
        )
    assert report.ok and report.entries == rows == 5
