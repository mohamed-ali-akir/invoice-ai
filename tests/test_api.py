import html
import random
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.api.auth import safe_next
from invoice_ai.domain.document import OcrDocument, OcrPage
from invoice_ai.domain.models import Invoice, Party, RawInvoice
from invoice_ai.domain.rules import RuleContext
from invoice_ai.extraction.ollama import OllamaError
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.storage.db import MAX_ATTEMPTS, DocumentRow, Store, check_password, hash_password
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
        allowed_hosts=("testserver",),
    )
    seed_known_vendor(store, inv, tmp_path)
    store.add_user("alice", PASSWORD, "approver")
    store.add_user("bob", PASSWORD, "reviewer")
    store.add_user("carol", PASSWORD, "approver")
    client = TestClient(create_app(config))
    login(client, "alice")
    return client, worker


PASSWORD = "mot-de-passe-de-test-assez-long"


def seed_known_vendor(store: Store, inv: SynthInvoice, tmp_path: Path) -> None:
    """Une facture plus ancienne du même fournisseur, déjà approuvée : son IBAN est connu, et la
    facture testée suit le cas courant (une seule approbation)."""
    old = tmp_path / "ancienne.pdf"
    old.write_bytes(b"%PDF-1 ancienne")
    row, _ = store.add_document(old, tmp_path / "app" / "files")
    vendor = Party(name=inv.vendor.name, vat_id=inv.vendor.vat_id, iban=inv.vendor.iban)
    store.save_result(
        row.id,
        status="approved",
        raw=RawInvoice(invoice_number="ANCIENNE-1"),
        invoice=Invoice(
            invoice_number="ANCIENNE-1",
            invoice_date=REF - timedelta(days=300),
            vendor=vendor,
            total=Decimal("1.00"),
        ),
        issues=[],
        evidence={},
        confidence={},
        document=OcrDocument("ancienne", "text_layer", (OcrPage(1, 600, 800, ()),)),
        timings={},
        model="fake",
    )


def login(client: TestClient, username: str) -> None:
    client.cookies.clear()
    response = client.post(
        "/login", data={"username": username, "password": PASSWORD}, follow_redirects=False
    )
    assert response.status_code == 303, response.text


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
        data={"total": good_total, "action": "approve"},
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
        json={"values": {"invoice_date": "31/02/2026"}},
    )
    assert bad_date.status_code == 422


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
    refused = client.post(url, json={"values": {}})
    assert refused.status_code == 422 and "total_mismatch" in refused.json()["detail"]
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "needs_review"

    reason = "avoir partiel confirmé par téléphone"
    done = client.post(url, json={"values": {}, "override_reason": reason})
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
        json={"values": {"currency": "usd"}, "approve": False},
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
        data={"invoice_date": "31/02/2026 & co", "action": "save"},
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
    names = {d["filename"] for d in client.get("/api/documents").json()}
    assert names == {"ancienne.pdf"}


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
        json={"values": {"invoice_number": "AUTRE-1"}, "approve": False},
    )
    good_total = format(inv.subtotal + inv.tax_amount, "f")
    first_approval = client.post(
        f"/api/documents/{second}/review",
        json={"values": {"total": good_total}},
    )
    assert first_approval.status_code == 200, first_approval.text
    assert "duplicate" not in {i["code"] for i in first_approval.json()["issues"]}
    assert first_approval.json()["confidence"]["invoice_number"] > 0.9
    # Le doublon a disparu, mais il a été vu : une seconde personne doit approuver.
    assert first_approval.json()["status"] == "needs_review"
    assert first_approval.json()["approvals"] == ["alice"]
    login(client, "carol")
    approved = client.post(f"/api/documents/{second}/review", json={"values": {}})
    assert approved.json()["status"] == "approved"


class LockedStore(Store):
    def __init__(self, path: Path, stop: threading.Event) -> None:
        super().__init__(path)
        self.calls = 0
        self.stop_event = stop

    def claim_next(self, at: datetime | None = None) -> DocumentRow | None:
        self.calls += 1
        if self.calls >= 2:
            self.stop_event.set()
        raise sqlite3.OperationalError("database is locked")


def test_logout_ends_the_session_even_for_a_copied_token(
    app_parts: tuple[TestClient, Worker],
) -> None:
    client, _ = app_parts
    login(client, "alice")
    copied = dict(client.cookies)
    assert client.post("/logout", follow_redirects=False).status_code == 303
    client.cookies.update(copied)
    assert client.get("/api/documents").status_code == 401


class BrokenContextStore(Store):
    def rule_context(self, *args: object, **kwargs: object) -> RuleContext:
        raise sqlite3.OperationalError("disk I/O error")


def test_database_error_before_processing_does_not_leave_the_document_stuck(
    tmp_path: Path, invoice: tuple[SynthInvoice, Path]
) -> None:
    _, path = invoice
    store = BrokenContextStore(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=FixedExtractor(RawInvoice()),
        model="fake",
    )
    assert worker.process_one()
    after = store.get(row.id)
    assert after is not None and after.status != "processing"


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


def test_everything_requires_a_session(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    client.cookies.clear()
    assert client.get("/api/documents").status_code == 401
    assert client.post("/api/documents", files=[("files", ("f.pdf", b"%PDF-1"))]).status_code == 401
    page = client.get("/documents/1", follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"] == "/login?next=%2Fdocuments%2F1"
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_wrong_password_and_forged_cookie_are_refused(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    client.cookies.clear()
    bad = client.post("/login", data={"username": "alice", "password": "devine"})
    assert bad.status_code == 401 and "identifiants incorrects" in bad.text
    client.cookies.set("invoice_ai_session", "YWxpY2U=.9999999999.0000")
    assert client.get("/api/documents").status_code == 401


def test_cross_site_form_post_is_refused(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    doc_id = processed(client, worker, invoice[1])
    attack = client.post(
        f"/documents/{doc_id}/review",
        data={"vendor.iban": "FR8909710020118316216477863", "action": "approve"},
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert attack.status_code == 403
    detail = client.get(f"/api/documents/{doc_id}").json()
    assert detail["status"] == "needs_review" and detail["corrections"] == []


def test_unknown_host_header_is_refused(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    assert client.get("/api/stats", headers={"Host": "rebind.attacker.example"}).status_code == 400


def test_pages_cannot_be_framed(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    response = client.get("/")
    assert response.headers["X-Frame-Options"] == "DENY"


def test_reviewer_cannot_approve(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    inv, path = invoice
    doc_id = processed(client, worker, path)
    login(client, "bob")
    good_total = format(inv.subtotal + inv.tax_amount, "f")
    url = f"/api/documents/{doc_id}/review"
    assert client.post(url, json={"values": {"total": good_total}}).status_code == 403
    saved = client.post(url, json={"values": {"total": good_total}, "approve": False})
    assert saved.status_code == 200 and saved.json()["reviewed_by"] == "bob"


def test_approved_invoice_is_locked(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    inv, path = invoice
    doc_id = processed(client, worker, path)
    url = f"/api/documents/{doc_id}/review"
    good_total = format(inv.subtotal + inv.tax_amount, "f")
    assert client.post(url, json={"values": {"total": good_total}}).status_code == 200
    relock = client.post(
        url, json={"values": {"vendor.iban": "FR8909710020118316216477863"}, "approve": False}
    )
    assert relock.status_code == 409
    assert client.get(f"/api/documents/{doc_id}").json()["invoice"]["vendor"]["iban"] != (
        "FR8909710020118316216477863"
    )


def test_approval_of_a_disabled_account_no_longer_counts(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    inv, path = invoice
    doc_id = processed(client, worker, path)
    url = f"/api/documents/{doc_id}/review"
    good_total = format(inv.subtotal + inv.tax_amount, "f")
    first = client.post(url, json={"values": {"total": good_total, "vendor.name": "Autre SARL"}})
    assert first.json()["approvals"] == ["alice"]
    store_of(client).set_active("alice", False)
    login(client, "carol")
    alone = client.post(url, json={"values": {}, "override_reason": "contrôlé"}).json()
    assert alone["status"] == "needs_review" and alone["approvals"] == ["carol"]


def test_hand_typed_iban_needs_a_second_person(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    inv, path = invoice
    doc_id = processed(client, worker, path)
    url = f"/api/documents/{doc_id}/review"
    good_total = format(inv.subtotal + inv.tax_amount, "f")
    values = {"total": good_total, "vendor.iban": "FR8909710020118316216477863"}
    reason = "nouveau RIB confirmé par téléphone"
    edited = client.post(url, json={"values": values, "override_reason": reason}).json()
    assert edited["status"] == "needs_review" and edited["approvals"] == ["alice"]
    assert "iban_changed" in edited["flags"] and "corrigé:vendor.iban" in edited["flags"]
    again = client.post(url, json={"values": {}, "override_reason": reason}).json()
    assert again["status"] == "needs_review"
    login(client, "carol")
    done = client.post(url, json={"values": {}, "override_reason": reason}).json()
    assert done["status"] == "approved"


def test_correction_after_first_approval_restarts_the_count(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    inv, path = invoice
    doc_id = processed(client, worker, path)
    url = f"/api/documents/{doc_id}/review"
    good_total = format(inv.subtotal + inv.tax_amount, "f")
    reason = "contrôlé"
    values = {"total": good_total, "vendor.name": "Autre Nom SARL"}
    assert client.post(url, json={"values": values}).json()["approvals"] == ["alice"]
    login(client, "carol")
    changed = client.post(url, json={"values": {"purchase_order": "BC-99"}}).json()
    assert changed["status"] == "needs_review" and changed["approvals"] == ["carol"]
    login(client, "alice")
    assert client.post(url, json={"values": {}, "override_reason": reason}).json()["status"] == (
        "approved"
    )


def test_renaming_the_vendor_does_not_hide_a_changed_iban(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path], tmp_path: Path
) -> None:
    client, worker = app_parts
    inv, path = invoice
    raw = oracle_raw(inv)
    fraud = raw.vendor.model_copy(update={"iban": "FR8909710020118316216477863"})
    worker.extractor = FixedExtractor(raw.model_copy(update={"vendor": fraud}))
    doc_id = processed(client, worker, path)
    extracted = client.get(f"/api/documents/{doc_id}").json()
    assert "iban_changed" in {i["code"] for i in extracted["issues"]}
    url = f"/api/documents/{doc_id}/review"
    good_total = format(inv.subtotal + inv.tax_amount, "f")
    renamed = {"total": good_total, "vendor.name": "Fournisseur Inconnu", "vendor.vat_id": ""}
    result = client.post(url, json={"values": renamed}).json()
    assert result["status"] == "needs_review" and "iban_changed" in result["flags"]


@pytest.mark.parametrize(
    ("target", "expected"),
    [("/documents/3", "/documents/3"), ("https://evil.example", "/"), ("//evil.example", "/")],
)
def test_login_redirect_stays_local(target: str, expected: str) -> None:
    assert safe_next(target) == expected


@dataclass
class FlakyExtractor:
    """Ollama indisponible pour les `outages` premiers appels."""

    raw: RawInvoice
    outages: int
    calls: int = 0

    def extract(self, document: OcrDocument) -> RawInvoice:
        self.calls += 1
        if self.calls <= self.outages:
            raise OllamaError("Ollama injoignable sur http://127.0.0.1:11434 : délai dépassé")
        return self.raw


def flaky_worker(store: Store, inv: SynthInvoice, outages: int) -> Worker:
    return Worker(
        store=store,
        loader=load_document_with_images,
        extractor=FlakyExtractor(oracle_raw(inv), outages),
        model="fake",
        today=lambda: REF,
        retry_delay=0.0,
    )


def test_ollama_outage_is_retried(tmp_path: Path, invoice: tuple[SynthInvoice, Path]) -> None:
    inv, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    worker = flaky_worker(store, inv, outages=1)
    assert worker.process_one()
    assert (store.get(row.id) or row).status == "queued"
    assert worker.process_one()
    assert (store.get(row.id) or row).status == "needs_review"


def test_ollama_outage_gives_up_after_max_attempts(
    tmp_path: Path, invoice: tuple[SynthInvoice, Path]
) -> None:
    inv, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    worker = flaky_worker(store, inv, outages=99)
    while worker.process_one():
        pass
    final = store.get(row.id)
    assert final is not None and final.status == "failed" and final.attempts == MAX_ATTEMPTS


def test_session_cookie_flags_and_password_hash(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    client.cookies.clear()
    response = client.post(
        "/login", data={"username": "alice", "password": PASSWORD}, follow_redirects=False
    )
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "max-age=36000" in cookie
    assert hash_password(PASSWORD).startswith("scrypt$")
    assert check_password(PASSWORD, hash_password(PASSWORD))
    assert not check_password("autre", hash_password(PASSWORD))


def store_of(client: TestClient) -> Store:
    app = client.app
    assert isinstance(app, FastAPI)
    store: Store = app.state.store
    return store


def test_disabled_account_loses_its_open_session(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    assert client.get("/api/stats").status_code == 200
    store_of(client).set_active("alice", False)
    assert client.get("/api/stats").status_code == 401


def test_password_change_ends_other_sessions(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    store_of(client).set_password("alice", "nouveau-mot-de-passe-long")
    assert client.get("/api/stats").status_code == 401


def test_repeated_login_failures_are_throttled(app_parts: tuple[TestClient, Worker]) -> None:
    client, _ = app_parts
    client.cookies.clear()
    for _ in range(5):
        assert client.post("/login", data={"username": "bob", "password": "x"}).status_code == 401
    blocked = client.post("/login", data={"username": "bob", "password": PASSWORD})
    assert blocked.status_code == 429


def test_session_key_lives_outside_the_database(
    app_parts: tuple[TestClient, Worker], tmp_path: Path
) -> None:
    client, _ = app_parts
    store = store_of(client)
    key = store.path.parent / "session.key"
    assert key.exists() and len(key.read_text(encoding="ascii").strip()) == 64
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


def test_outage_does_not_block_the_queue(
    tmp_path: Path, invoice: tuple[SynthInvoice, Path]
) -> None:
    inv, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    worker = flaky_worker(store, inv, outages=1)
    worker.retry_delay = 3600.0
    started = time.perf_counter()
    assert worker.process_one()
    assert not worker.process_one()  # en attente de son nouvel essai : la file ne le reprend pas
    assert time.perf_counter() - started < 30
    later = store.get(row.id)
    assert later is not None and later.status == "queued"


def test_health_needs_no_session_and_reports_the_model(
    app_parts: tuple[TestClient, Worker],
) -> None:
    client, _ = app_parts
    client.cookies.clear()
    ok = client.get("/health")
    assert ok.status_code == 200 and ok.json()["database"] == "ok"
    app = client.app
    assert isinstance(app, FastAPI)
    config_down = AppConfig(
        store=store_of(client),
        files_dir=Path("unused"),
        worker=app_parts[1],
        background_workers=0,
        allowed_hosts=("testserver",),
        model_available=lambda: False,
    )
    down = TestClient(create_app(config_down)).get("/health")
    assert down.status_code == 503 and down.json()["model_available"] is False


def test_review_page_shows_the_invoice_lines(
    app_parts: tuple[TestClient, Worker], invoice: tuple[SynthInvoice, Path]
) -> None:
    client, worker = app_parts
    inv, path = invoice
    doc_id = processed(client, worker, path)
    page = client.get(f"/documents/{doc_id}").text
    assert "Lignes de la facture" in page
    assert "ancrage" in page and "pas une probabilité" in page
    assert all(html.escape(line.description) in page for line in inv.lines)
