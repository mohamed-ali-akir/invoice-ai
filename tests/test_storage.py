import threading
from decimal import Decimal
from pathlib import Path

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import FieldEvidence
from invoice_ai.domain.models import Invoice, Issue, Party, RawInvoice
from invoice_ai.storage.db import MAX_ATTEMPTS, Store, match_key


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
