import json
import sqlite3
import threading
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import FieldEvidence
from invoice_ai.domain.models import Invoice, Issue, Party, RawInvoice
from invoice_ai.storage.db import (
    MAX_ATTEMPTS,
    MIGRATIONS,
    SCHEMA,
    DocumentLocked,
    Store,
    check_password,
    match_key,
)


def make_store(tmp_path: Path) -> Store:
    return Store(tmp_path / "db.sqlite3")


def upload(tmp_path: Path, store: Store, content: bytes, name: str = "a.pdf") -> int:
    source = tmp_path / name
    source.write_bytes(content)
    row, _ = store.add_document(source, tmp_path / "files")
    return row.id


def test_same_file_twice_is_not_queued_twice(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    source = tmp_path / "x.pdf"
    source.write_bytes(b"%PDF fake")
    first, new1 = store.add_document(source, tmp_path / "files")
    second, new2 = store.add_document(source, tmp_path / "files")
    assert (new1, new2) == (True, False)
    assert first.id == second.id
    assert Path(first.path).read_bytes() == b"%PDF fake"


def test_queue_claims_each_document_once_across_threads(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    ids = {upload(tmp_path, store, f"doc {i}".encode(), f"{i}.pdf") for i in range(20)}
    claimed: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        while (row := store.claim_next()) is not None:
            with lock:
                claimed.append(row.id)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(ids)
    assert store.counts() == {"processing": 20}


def test_stale_processing_documents_are_requeued(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    upload(tmp_path, store, b"x")
    assert store.claim_next() is not None
    assert store.requeue_stale() == 1
    assert store.counts() == {"queued": 1}


def save(store: Store, document_id: int, vendor: str, number: str, status: str) -> None:
    word = OcrWord(number, 0.9, BBox(10, 20, 30, 12), 1)
    document = OcrDocument("x", "ocr", (OcrPage(1, 600, 800, (word,)),))
    store.save_result(
        document_id,
        status=status,
        raw=RawInvoice(invoice_number=number),
        invoice=Invoice(invoice_number=number, vendor=Party(name=vendor), total=Decimal("1.50")),
        issues=[Issue(code="c", field="total", severity="warning", message="m")],
        evidence={"invoice_number": FieldEvidence("invoice_number", number, 1.0, 0.9, (word,))},
        confidence={"invoice_number": 0.9},
        document=document,
        timings={"ocr": 0.1},
        model="fake",
    )


def test_results_round_trip_with_evidence_boxes(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    doc_id = upload(tmp_path, store, b"x")
    save(store, doc_id, "Durand SAS", "F-1", "needs_review")
    stored = store.extraction(doc_id)
    assert stored is not None
    assert stored.invoice.total == Decimal("1.50")
    assert stored.issues[0].code == "c"
    assert stored.evidence["invoice_number"]["words"][0] == {
        "text": "F-1",
        "confidence": 0.9,
        "page": 1,
        "bbox": [10, 20, 30, 12],
    }
    assert stored.pages == [{"number": 1, "width": 600, "height": 800}]
    row = store.get(doc_id)
    assert row is not None and row.status == "needs_review"


def test_duplicate_lookup_ignores_case_spacing_and_self(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    first = upload(tmp_path, store, b"1", "1.pdf")
    second = upload(tmp_path, store, b"2", "2.pdf")
    save(store, first, "Durand SAS", "FAC-001", "approved")
    assert store.is_duplicate(second, "DURAND  sas", "fac 001")
    assert not store.is_duplicate(first, "Durand SAS", "FAC-001")
    assert not store.is_duplicate(second, "Durand SAS", "FAC-002")
    assert match_key(" F-1 ") == "f1"


def test_review_keeps_history(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add_user("alice", "un-mot-de-passe-long", "approver")
    doc_id = upload(tmp_path, store, b"x")
    save(store, doc_id, "Durand SAS", "F-1", "needs_review")
    corrected = Invoice(invoice_number="F-10", vendor=Party(name="Durand SAS"))
    store.apply_review(
        doc_id,
        invoice=corrected,
        corrections={"invoice_number": ("F-1", "F-10")},
        issues=[],
        confidence={"invoice_number": 1.0},
        reviewer="alice",
        approve=True,
    )
    row = store.get(doc_id)
    assert row is not None and row.status == "approved" and row.reviewed_by == "alice"
    stored = store.extraction(doc_id)
    assert stored is not None and stored.invoice.invoice_number == "F-10"
    assert store.corrections(doc_id)[0]["new_value"] == "F-10"
    assert [e["action"] for e in store.events(doc_id)] == [
        "queued",
        "needs_review",
        "approved_by_human",
    ]
    assert stored.issues == [] and stored.confidence == {"invoice_number": 1.0}


def test_second_copy_saved_as_approved_is_held_for_review(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    first = upload(tmp_path, store, b"1", "1.pdf")
    second = upload(tmp_path, store, b"2", "2.pdf")
    save(store, first, "Durand SAS", "FAC-001", "approved")
    # Le travailleur du second document a validé avant que le premier ne soit enregistré.
    save(store, second, "Durand SAS", "FAC-001", "approved")
    row = store.get(second)
    assert row is not None and row.status == "needs_review"
    stored = store.extraction(second)
    assert stored is not None and "duplicate" in {i.code for i in stored.issues}


def test_document_that_keeps_crashing_ends_failed(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    doc_id = upload(tmp_path, store, b"x")
    for _ in range(MAX_ATTEMPTS):
        assert store.claim_next() is not None
        store.requeue_stale()
    row = store.get(doc_id)
    assert row is not None and row.status == "failed"
    assert row.error is not None and "tentatives" in row.error


def test_failed_document_is_requeued_when_uploaded_again(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    doc_id = upload(tmp_path, store, b"x")
    assert store.claim_next() is not None
    store.mark_failed(doc_id, "Ollama injoignable")
    row, new = store.add_document(tmp_path / "a.pdf", tmp_path / "files")
    assert (row.id, row.status, row.error, new) == (doc_id, "queued", None, True)
    assert store.events(doc_id)[-1]["action"] == "requeued"
    assert store.claim_next() is not None


def save_invoice(store: Store, document_id: int, invoice: Invoice, status: str) -> None:
    store.save_result(
        document_id,
        status=status,
        raw=RawInvoice(invoice_number=invoice.invoice_number),
        invoice=invoice,
        issues=[],
        evidence={},
        confidence={},
        document=OcrDocument("x", "ocr", (OcrPage(1, 600, 800, ()),)),
        timings={},
        model="fake",
    )


def new_doc(store: Store, tmp_path: Path, name: str) -> int:
    source = tmp_path / name
    source.write_bytes(name.encode())
    row, _ = store.add_document(source, tmp_path / "files")
    return row.id


def test_vendor_ibans_come_from_approved_invoices_only(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    vendor = Party(name="Durand SAS", vat_id="FR40303265045", iban="FR1420041010050500013M02606")
    approved = new_doc(store, tmp_path, "a")
    save_invoice(store, approved, Invoice(invoice_number="1", vendor=vendor), "approved")
    pending = new_doc(store, tmp_path, "b")
    fraud = Party(name="Durand SAS", iban="FR8909710020118316216477863")
    save_invoice(store, pending, Invoice(invoice_number="2", vendor=fraud), "needs_review")
    renamed = Invoice(invoice_number="3", vendor=Party(name="DURAND", vat_id="FR 40303265045"))
    assert store.vendor_ibans(pending, renamed) == frozenset({vendor.iban})
    assert store.vendor_ibans(pending, Invoice(vendor=Party(name="Autre SARL"))) is None


def test_similar_invoice_finds_same_total_near_date_other_number(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    first = new_doc(store, tmp_path, "a")
    base = Invoice(
        invoice_number="FAC-1",
        invoice_date=date(2026, 5, 1),
        vendor=Party(name="Durand SAS"),
        total=Decimal("180.00"),
    )
    save_invoice(store, first, base, "approved")
    second = new_doc(store, tmp_path, "b")
    resent = base.model_copy(
        update={"invoice_number": "FAC-1-B", "invoice_date": date(2026, 5, 20)}
    )
    assert "FAC-1" in (store.similar_invoice(second, resent) or "")
    later = resent.model_copy(update={"invoice_date": date(2026, 9, 1)})
    assert store.similar_invoice(second, later) is None
    other_total = resent.model_copy(update={"total": Decimal("181.00")})
    assert store.similar_invoice(second, other_total) is None


def test_fresh_database_is_at_latest_schema(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    assert store.schema_version == len(MIGRATIONS)
    assert make_store(tmp_path).schema_version == len(MIGRATIONS)


def test_old_database_is_migrated_without_losing_data(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.execute(
        "INSERT INTO documents (filename, path, sha256, status, created_at, updated_at)"
        " VALUES ('a.pdf', 'x', 'h', 'approved', 't', 't')"
    )
    db.execute("INSERT INTO settings (key, value) VALUES ('session_secret', 'ab')")
    db.commit()
    db.close()
    store = Store(path)
    assert store.schema_version == len(MIGRATIONS)
    assert [r.filename for r in store.documents()] == ["a.pdf"]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


def test_migration_recomputes_fraud_flags_of_old_documents(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.execute(
        "INSERT INTO documents (filename, path, sha256, status, created_at, updated_at)"
        " VALUES ('a.pdf', 'x', 'h', 'needs_review', 't', 't')"
    )
    issues = [
        {"code": "duplicate", "field": "invoice_number", "severity": "error", "message": "m"},
        {"code": "total_mismatch", "field": "total", "severity": "error", "message": "m"},
    ]
    db.execute(
        "INSERT INTO extractions VALUES (1, '{}', '{}', ?, '{}', '{}', 'ocr', '', 1.0, '[]',"
        " '{}', 'm', 't')",
        (json.dumps(issues),),
    )
    db.execute(
        "INSERT INTO corrections (document_id, field, old_value, new_value, reviewer, created_at)"
        " VALUES (1, 'vendor.iban', 'a', 'b', 'eve', 't'), (1, 'total', '1', '2', 'eve', 't')"
    )
    db.commit()
    db.close()
    store = Store(path)
    assert store.flags(1) == {"duplicate", "corrigé:vendor.iban"}


def test_backup_is_a_readable_copy(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    new_doc(store, tmp_path, "a")
    store.backup(tmp_path / "save" / "copy.sqlite3")
    copy = Store(tmp_path / "save" / "copy.sqlite3")
    assert [r.id for r in copy.documents()] == [r.id for r in store.documents()]


def test_account_changes_bump_session_version(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add_user("alice", "un-mot-de-passe-long", "reviewer")
    before = store.user("alice")
    store.set_role("alice", "approver")
    store.set_password("alice", "autre-mot-de-passe-long")
    after = store.user("alice")
    assert before is not None and after is not None
    assert after.role == "approver" and after.session_version == before.session_version + 2
    assert store.authenticate("alice", "un-mot-de-passe-long") is None
    assert store.authenticate("alice", "autre-mot-de-passe-long") is not None
    store.set_active("alice", False)
    assert store.authenticate("alice", "autre-mot-de-passe-long") is None
    assert store.user_count() == 0


def test_uploader_is_recorded(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    source = tmp_path / "f.pdf"
    source.write_bytes(b"x")
    row, _ = store.add_document(source, tmp_path / "files", uploaded_by="bob")
    assert any("déposé par bob" in (e["detail"] or "") for e in store.events(row.id))


def test_malformed_password_hash_is_a_refusal() -> None:
    assert not check_password("x", "pas-une-empreinte")
    assert not check_password("x", "scrypt$zz$00")


def test_approved_document_cannot_be_rewritten_by_a_late_review(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    doc = new_doc(store, tmp_path, "a")
    invoice = Invoice(invoice_number="1", vendor=Party(name="Durand SAS"))
    save_invoice(store, doc, invoice, "approved")
    with pytest.raises(DocumentLocked):
        store.apply_review(
            doc,
            invoice=invoice,
            corrections={},
            issues=[],
            confidence={},
            reviewer="alice",
            approve=True,
        )
    row = store.get(doc)
    assert row is not None and row.status == "approved"
