"""Sondes du juge qui ont réussi, figées en tests : chacune échouait avant son correctif."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.cli import main
from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.models import Invoice, Issue, Party, RawInvoice, RawLineItem, RawParty
from invoice_ai.extraction.extractor import LlmExtractor
from invoice_ai.ocr.loader import LoadedDocument
from invoice_ai.storage.db import Store
from invoice_ai.worker import Worker

REF = date(2026, 6, 15)
IBAN = "FR1420041010050500013M02606"
PASSWORD = "mot-de-passe-assez-long"
EMPTY = OcrDocument("s", "text_layer", (OcrPage(1, 600, 800, ()),))


def text_layer_loader(tokens: list[str]) -> object:
    words = tuple(
        OcrWord(t, 1.0, BBox(10 + i * 20, 10 + i * 20, 50, 12), i) for i, t in enumerate(tokens)
    )

    def loader(p: Path) -> LoadedDocument:
        page = OcrPage(1, 600, 800, words)
        image = Image.new("RGB", (600, 800), "white")
        return LoadedDocument(OcrDocument(str(p), "text_layer", (page,)), (image,))

    return loader


class FixedRaw:
    def __init__(self, raw: RawInvoice) -> None:
        self.raw = raw

    def extract(self, doc: OcrDocument) -> RawInvoice:
        return self.raw


def test_s1_server_workers_keep_the_auto_approve_ceiling(tmp_path: Path) -> None:
    """S1 : les travailleurs lancés par create_app oubliaient `auto_approve_max`."""
    raw = RawInvoice(
        language="fr",
        invoice_number="FAC-60000",
        invoice_date="01/06/2026",
        due_date="01/07/2026",
        currency="EUR",
        vendor=RawParty(name="Durand SAS", vat_id="FR40303265045", iban=IBAN),
        customer=RawParty(name="Client SA"),
        subtotal="50000.00",
        tax_rate="20 %",
        tax_amount="10000.00",
        total="60000.00",
        line_items=[
            RawLineItem(description="x", quantity="1", unit_price="50000.00", amount="50000.00")
        ],
    )
    tokens = ["Durand", "SAS", "FAC-60000", "01/06/2026", "01/07/2026", "FR40303265045", IBAN]
    tokens += ["50000.00", "10000.00", "60000.00", "EUR"]
    store = Store(tmp_path / "db.sqlite3")
    seed = tmp_path / "seed.pdf"
    seed.write_bytes(b"%PDF-1 seed")
    r0, _ = store.add_document(seed, tmp_path / "files")
    vendor = Party(name="Durand SAS", vat_id="FR40303265045", iban=IBAN)
    store.save_result(
        r0.id,
        status="approved",
        raw=RawInvoice(invoice_number="OLD-1"),
        invoice=Invoice(
            invoice_number="OLD-1",
            invoice_date=date(2025, 1, 1),
            vendor=vendor,
            total=Decimal("1.00"),
        ),
        issues=[],
        evidence={},
        confidence={},
        document=EMPTY,
        timings={},
        model="fake",
    )
    store.add_user("alice", PASSWORD, "approver")
    worker = Worker(
        store=store,
        loader=text_layer_loader(tokens),  # type: ignore[arg-type]
        extractor=FixedRaw(raw),
        model="fake",
        today=lambda: REF,
        auto_approve_max=Decimal(10000),
    )
    config = AppConfig(
        store=store,
        files_dir=tmp_path / "files",
        worker=worker,
        background_workers=1,
        today=lambda: REF,
        allowed_hosts=("testserver",),
    )
    with TestClient(create_app(config)) as client:
        form = {"username": "alice", "password": PASSWORD}
        assert client.post("/login", data=form, follow_redirects=False).status_code == 303
        files = [("files", ("grosse.pdf", b"%PDF-1.4\nbody"))]
        doc_id = client.post("/api/documents", files=files).json()[0]["id"]
        for _ in range(100):
            detail = client.get(f"/api/documents/{doc_id}").json()
            if detail["status"] not in ("queued", "processing"):
                break
            time.sleep(0.1)
    assert detail["status"] == "needs_review", detail["status"]


def test_s3_forged_approval_is_detected_by_audit_verify(tmp_path: Path) -> None:
    """S3 : une ligne insérée directement dans `approvals` passait inaperçue."""
    store = Store(tmp_path / "invoice-ai.sqlite3")
    store.add_user("alice", PASSWORD, "approver")
    store.add_user("carol", PASSWORD, "approver")
    f = tmp_path / "f.pdf"
    f.write_bytes(b"%PDF-1")
    row, _ = store.add_document(f, tmp_path / "files")
    vendor = Party(name="Durand SAS", iban="FR8909710020118316216477863")
    inv = Invoice(invoice_number="F-1", vendor=vendor, total=Decimal("500.00"))
    issue = Issue(code="iban_changed", field="vendor.iban", severity="error", message="IBAN")
    store.save_result(
        row.id,
        status="needs_review",
        raw=RawInvoice(invoice_number="F-1"),
        invoice=inv,
        issues=[issue],
        evidence={},
        confidence={},
        document=EMPTY,
        timings={},
        model="fake",
    )
    db = sqlite3.connect(store.path)
    db.execute(
        "INSERT INTO approvals (document_id, username, at) VALUES (?, ?, ?)",
        (row.id, "carol", "2026-06-15T00:00:00+00:00"),
    )
    db.commit()
    db.close()
    store.apply_review(
        row.id,
        invoice=inv,
        corrections={},
        issues=[],
        confidence={},
        reviewer="alice",
        approve=True,
    )
    report = store.verify_audit_log()
    assert not report.ok
    assert any("approvals" in p for p in report.problems), report.problems
    assert main(["audit", "verify", "--data", str(tmp_path)]) == 1


def test_s3_audit_verify_does_not_migrate_and_rebuild_a_dropped_chain(tmp_path: Path) -> None:
    """Variante du juge : audit_log supprimée et version remise à 4 ; `audit verify` migrait et
    reconstruisait une chaîne neuve à partir des tables falsifiées."""
    store = Store(tmp_path / "invoice-ai.sqlite3")
    f = tmp_path / "f.pdf"
    f.write_bytes(b"%PDF-1")
    store.add_document(f, tmp_path / "files")
    db = sqlite3.connect(store.path, isolation_level=None)
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
        db.execute(f"DROP TRIGGER {name}")
    db.execute("DROP TABLE audit_log")
    db.execute("UPDATE events SET detail = 'falsifié'")
    db.execute("PRAGMA user_version = 4")
    db.close()
    assert main(["audit", "verify", "--data", str(tmp_path)]) == 1
    with sqlite3.connect(store.path) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 4


def test_s3_dropped_triggers_are_reported(tmp_path: Path) -> None:
    store = Store(tmp_path / "invoice-ai.sqlite3")
    db = sqlite3.connect(store.path, isolation_level=None)
    db.execute("DROP TRIGGER events_no_update")
    db.close()
    report = store.verify_audit_log()
    assert any("events_no_update" in p for p in report.problems), report.problems


def test_s3_unreadable_entry_is_reported_not_a_crash(tmp_path: Path) -> None:
    store = Store(tmp_path / "invoice-ai.sqlite3")
    f = tmp_path / "f.pdf"
    f.write_bytes(b"%PDF-1")
    store.add_document(f, tmp_path / "files")
    db = sqlite3.connect(store.path, isolation_level=None)
    db.execute("DROP TRIGGER audit_log_no_update")
    db.execute("UPDATE audit_log SET payload = 'pas du json'")
    db.close()
    report = store.verify_audit_log()
    assert any("illisible" in p for p in report.problems), report.problems


def test_s4_llm_validation_error_does_not_log_invoice_values(tmp_path: Path) -> None:
    """S4 : le message de ValidationError (avec `input_value`) finissait dans le journal."""
    secret = IBAN

    class BadLlm:
        def chat(self, messages: list[dict[str, str]], schema: dict[str, object]) -> str:
            return json.dumps({"invoice_number": "FAC-1", "extra_iban": secret})

    store = Store(tmp_path / "db.sqlite3")
    f = tmp_path / "f.pdf"
    f.write_bytes(b"%PDF-1")
    store.add_document(f, tmp_path / "files")
    worker = Worker(
        store=store,
        loader=text_layer_loader([secret]),  # type: ignore[arg-type]
        extractor=LlmExtractor(client=BadLlm()),
        model="fake",
    )
    assert worker.process_one()
    with store.connect() as db:
        logged = [r[0] for r in db.execute("SELECT payload FROM audit_log")]
        logged += [r[0] or "" for r in db.execute("SELECT detail FROM events")]
        logged += [r[0] or "" for r in db.execute("SELECT error FROM documents")]
    assert logged and all(secret not in text for text in logged)
    assert any("extra_iban" in text for text in logged), "le champ fautif reste nommé"


def test_s2_iban_of_another_vendor_is_not_accepted_through_its_vat_number(tmp_path: Path) -> None:
    """S2 : les IBAN connus étaient l'union « même nom OU même TVA » ; une facture au nom d'un
    fournisseur connu, avec la TVA et l'IBAN d'un autre, passait pour connue."""
    legit, fraud = "FR1420041010050500013M02606", "FR8909710020118316216477863"
    raw = RawInvoice(
        language="fr",
        invoice_number="FAC-9500",
        invoice_date="01/06/2026",
        due_date="01/07/2026",
        currency="EUR",
        vendor=RawParty(name="Durand SAS", vat_id="FR83404833048", iban=fraud),
        customer=RawParty(name="Client SA"),
        subtotal="8000.00",
        tax_rate="20 %",
        tax_amount="1600.00",
        total="9600.00",
        line_items=[
            RawLineItem(description="x", quantity="1", unit_price="8000.00", amount="8000.00")
        ],
    )
    tokens = ["Durand", "SAS", "FAC-9500", "01/06/2026", "01/07/2026", "FR83404833048", fraud]
    tokens += ["8000.00", "1600.00", "9600.00", "EUR"]
    store = Store(tmp_path / "db.sqlite3")
    known = [("Durand SAS", "FR40303265045", legit), ("Complice SARL", "FR83404833048", fraud)]
    for idx, (name, vat, iban) in enumerate(known, 1):
        f = tmp_path / f"s{idx}.pdf"
        f.write_bytes(f"%PDF-1 seed {idx}".encode())
        r, _ = store.add_document(f, tmp_path / "files")
        store.save_result(
            r.id,
            status="approved",
            raw=RawInvoice(invoice_number=f"OLD-{idx}"),
            invoice=Invoice(
                invoice_number=f"OLD-{idx}",
                invoice_date=date(2025, 1, 1),
                vendor=Party(name=name, vat_id=vat, iban=iban),
                total=Decimal("10.00"),
            ),
            issues=[],
            evidence={},
            confidence={},
            document=EMPTY,
            timings={},
            model="fake",
        )
    target = tmp_path / "fraud.pdf"
    target.write_bytes(b"%PDF-1.4 fraud")
    row, _ = store.add_document(target, tmp_path / "files")
    worker = Worker(
        store=store,
        loader=text_layer_loader(tokens),  # type: ignore[arg-type]
        extractor=FixedRaw(raw),
        model="fake",
        today=lambda: REF,
        auto_approve_max=Decimal(10000),
    )
    assert worker.process_one()
    after = store.get(row.id)
    assert after is not None and after.status == "needs_review", after
    stored = store.extraction(row.id)
    assert stored is not None and "iban_changed" in {i.code for i in stored.issues}


def test_s5_valid_iban_two_digits_away_is_not_taken_as_read() -> None:
    """S5 : deux chiffres changés (clé mod 97 juste) passaient pour une erreur d'OCR."""
    from invoice_ai.ocr.crosscheck import unread

    legit, fraud = "FR7630004000031234567890143", "FR7630004000031234567899843"
    assert unread([fraud], f"IBAN : {legit}") == (fraud,)
    # Les confusions d'OCR (O pour 0, I pour 1) restent tolérées.
    assert unread([legit], "IBAN : FR763OO04000031234567890143") == ()
