import random
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.models import RawInvoice
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.storage.db import DocumentRow, Store
from invoice_ai.synth.model import SynthInvoice, build_invoice, make_vendor_pool
from invoice_ai.synth.raw import oracle_raw
from invoice_ai.synth.render import render_pdf
from invoice_ai.worker import Worker

REF = date(2026, 6, 15)


@dataclass
class FixedExtractor:
    raw: RawInvoice

    def extract(self, document: OcrDocument) -> RawInvoice:
        return self.raw


@pytest.fixture
def invoice(tmp_path: Path) -> tuple[SynthInvoice, Path]:
    rng = random.Random(3)
    pool = make_vendor_pool(rng)
    inv = build_invoice(1, rng, [p for p in pool if p.country == "FR"], [], REF, ["total_mismatch"])
    path = tmp_path / "facture.pdf"
    render_pdf(inv, path)
    return inv, path


@pytest.fixture
def app_parts(tmp_path: Path, invoice: tuple[SynthInvoice, Path]) -> tuple[TestClient, Worker]:
    inv, _ = invoice
    store = Store(tmp_path / "app" / "db.sqlite3")
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=FixedExtractor(oracle_raw(inv)),
        model="fake",
        today=lambda: REF,
    )
    config = AppConfig(
        store=store,
        files_dir=tmp_path / "app" / "files",
        worker=worker,
        background_workers=0,
        today=lambda: REF,
    )
    return TestClient(create_app(config)), worker


def test_upload_process_review_and_approve(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    inv, path = invoice
    with path.open("rb") as f:
        response = client.post("/api/documents", files=[("files", ("f.pdf", f, "application/pdf"))])
    assert response.status_code == 201
    doc_id = response.json()[0]["id"]
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "queued"

    assert worker.process_one()
    detail = client.get(f"/api/documents/{doc_id}").json()
    assert detail["status"] == "needs_review"
    assert "total_mismatch" in {i["code"] for i in detail["issues"]}
    assert detail["confidence"]["total"] == 0.0
    assert detail["evidence"]["invoice_number"]["words"]

    page = client.get(f"/documents/{doc_id}")
    assert page.status_code == 200
    assert "field flagged" in page.text and 'data-field="total"' in page.text
    image = client.get(f"/documents/{doc_id}/pages/1.jpg")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"

    good_total = format(inv.subtotal + inv.tax_amount, "f")
    response = client.post(
        f"/documents/{doc_id}/review",
        data={"total": good_total, "reviewer": "alice", "action": "approve"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    final = client.get(f"/api/documents/{doc_id}").json()
    assert final["status"] == "approved"
    assert final["reviewed_by"] == "alice"
    assert Decimal(final["invoice"]["total"]) == Decimal(good_total)
    assert final["corrections"][0]["field"] == "total"
    assert final["corrections"][0]["new_value"] == good_total
    assert "total_mismatch" not in {i["code"] for i in final["issues"]}
    assert final["confidence"]["total"] == 1.0


def test_same_file_is_not_queued_twice(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, _ = app_parts
    _, path = invoice
    ids = []
    for _ in range(2):
        with path.open("rb") as f:
            ids.append(client.post("/api/documents", files=[("files", ("f.pdf", f))]).json()[0])
    assert ids[0]["id"] == ids[1]["id"] and ids[1]["new"] is False


def test_bad_inputs_are_rejected(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    response = client.post("/api/documents", files=[("files", ("x.exe", b"MZ"))])
    assert response.status_code == 415
    assert client.get("/api/documents/999").status_code == 404
    _, path = invoice
    with path.open("rb") as f:
        doc_id = client.post("/api/documents", files=[("files", ("f.pdf", f))]).json()[0]["id"]
    worker.process_one()
    bad_date = client.post(
        f"/api/documents/{doc_id}/review",
        json={"values": {"invoice_date": "31/02/2026"}, "reviewer": "bob"},
    )
    assert bad_date.status_code == 422
    no_reviewer = client.post(
        f"/api/documents/{doc_id}/review", json={"values": {}, "reviewer": " "}
    )
    assert no_reviewer.status_code == 422


def test_dashboard_lists_documents(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    assert client.get("/").status_code == 200
    assert client.get("/review").status_code == 200


def processed(client: TestClient, worker: Worker, path: Path) -> int:
    with path.open("rb") as f:
        doc_id = client.post("/api/documents", files=[("files", ("f.pdf", f))]).json()[0]["id"]
    assert worker.process_one()
    return int(doc_id)


def test_approving_over_an_error_needs_a_reason(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    doc_id = processed(client, worker, invoice[1])
    url = f"/api/documents/{doc_id}/review"
    refused = client.post(url, json={"values": {}, "reviewer": "bob"})
    assert refused.status_code == 422 and "total_mismatch" in refused.json()["detail"]
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "needs_review"

    reason = "avoir partiel confirmé par téléphone"
    done = client.post(url, json={"values": {}, "reviewer": "bob", "override_reason": reason})
    assert done.status_code == 200
    final = done.json()
    assert final["status"] == "approved"
    override = final["events"][-1]
    assert override["action"] == "approved_with_override"
    assert "total_mismatch" in override["detail"] and reason in override["detail"]


def test_saving_without_approval_keeps_the_document_in_review(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    doc_id = processed(client, worker, invoice[1])
    response = client.post(
        f"/api/documents/{doc_id}/review",
        json={"values": {"currency": "usd"}, "reviewer": "bob", "approve": False},
    )
    assert response.status_code == 200
    detail = response.json()
    assert detail["status"] == "needs_review"
    assert detail["invoice"]["currency"] == "USD"
    assert "total_mismatch" in {i["code"] for i in detail["issues"]}


def test_form_error_is_shown_on_the_page(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    doc_id = processed(client, worker, invoice[1])
    response = client.post(
        f"/documents/{doc_id}/review",
        data={"invoice_date": "31/02/2026 & co", "reviewer": "bob", "action": "save"},
    )
    assert response.status_code == 200
    assert "31/02/2026 &amp; co" in response.text


def test_upload_checks_content_and_size(
    app_parts: tuple[TestClient, Worker], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = app_parts
    disguised = client.post("/api/documents", files=[("files", ("f.pdf", b"MZ\x90\x00"))])
    assert disguised.status_code == 415
    monkeypatch.setattr("invoice_ai.api.app.MAX_UPLOAD_BYTES", 2 * 1024 * 1024)
    big = b"%PDF-" + b"0" * (3 * 1024 * 1024)
    too_big = client.post("/api/documents", files=[("files", ("big.pdf", big))])
    assert too_big.status_code == 413
    assert client.get("/api/documents").json() == []


def test_uploaded_name_is_kept(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, _ = app_parts
    with invoice[1].open("rb") as f:
        row = client.post("/api/documents", files=[("files", ("Facture mars.pdf", f))]).json()[0]
    assert row["filename"] == "Facture mars.pdf"


class BrokenStore(Store):
    def save_result(self, *args: object, **kwargs: object) -> str:
        raise RuntimeError("disque plein")


def test_worker_survives_a_failure_after_processing(
    tmp_path: Path, invoice: tuple[SynthInvoice, Path]
) -> None:
    inv, path = invoice
    store = BrokenStore(tmp_path / "broken.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=FixedExtractor(oracle_raw(inv)),
        model="fake",
        today=lambda: REF,
    )
    assert worker.process_one()
    failed = store.get(row.id)
    assert failed is not None and failed.status == "failed"
    assert failed.error is not None and "disque plein" in failed.error
    assert not worker.process_one()


def test_upload_content_must_match_extension(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, _ = app_parts
    with invoice[1].open("rb") as f:
        response = client.post("/api/documents", files=[("files", ("f.png", f))])
    assert response.status_code == 415


def test_duplicate_flag_goes_away_when_the_original_is_corrected(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path], tmp_path: Path
) -> None:
    client, worker = app_parts
    inv, path = invoice
    first = processed(client, worker, path)
    copy = tmp_path / "copie.pdf"
    copy.write_bytes(path.read_bytes() + b"\n%copie\n")
    second = processed(client, worker, copy)
    flagged = client.get(f"/api/documents/{second}").json()
    assert "duplicate" in {i["code"] for i in flagged["issues"]}
    assert flagged["confidence"]["invoice_number"] == 0.0

    client.post(
        f"/api/documents/{first}/review",
        json={"values": {"invoice_number": "AUTRE-1"}, "reviewer": "bob", "approve": False},
    )
    good_total = format(inv.subtotal + inv.tax_amount, "f")
    approved = client.post(
        f"/api/documents/{second}/review",
        json={"values": {"total": good_total}, "reviewer": "bob"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["confidence"]["invoice_number"] > 0.9


class LockedStore(Store):
    def __init__(self, path: Path, stop: threading.Event) -> None:
        super().__init__(path)
        self.calls = 0
        self.stop_event = stop

    def claim_next(self) -> DocumentRow | None:
        self.calls += 1
        if self.calls >= 2:
            self.stop_event.set()
        raise sqlite3.OperationalError("database is locked")


def test_worker_loop_survives_database_errors(tmp_path: Path) -> None:
    stop = threading.Event()
    store = LockedStore(tmp_path / "locked.sqlite3", stop)
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=FixedExtractor(RawInvoice()),
        model="fake",
        stop=stop,
    )
    worker.run(poll_seconds=0.01)
    assert store.calls == 2
