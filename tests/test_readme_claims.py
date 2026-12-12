"""Affirmations du README sur ce que le logiciel ne fait pas encore : vérifiées, pour que le
README change le jour où elles deviennent fausses."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from invoice_ai.cli import build_parser
from invoice_ai.worker import Worker
from tests.einvoice_samples import cii_xml
from tests.test_api import app_parts, invoice  # noqa: F401  (fixtures pytest)

SUBJECTS = {
    "Factur-X",
    "OCR",
    "Extraction",
    "Règles",
    "Fraude",
    "Export",
    "Réception",
    "Sécurité",
    "Données personnelles",
    "Mesures",
}


def test_factur_x_xml_is_accepted_at_upload_and_read_without_llm(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
) -> None:
    client, worker = app_parts
    response = client.post("/api/documents", files=[("files", ("facture.xml", cii_xml()))])
    assert response.status_code in (200, 201, 202), response.text
    assert worker.process_one()
    detail = client.get(f"/api/documents/{response.json()[0]['id']}").json()
    assert detail["status"] != "failed", detail
    not_xml = client.post("/api/documents", files=[("files", ("facture.xml", b"%PDF-1.7"))])
    assert not_xml.status_code == 415


def test_there_is_no_mailbox_command() -> None:
    parser = build_parser()
    commands = next(a for a in parser._actions if a.dest == "command").choices
    assert commands
    assert not {"watch", "imap", "inbox"} & set(commands)


def test_readme_gives_a_proof_mode_for_every_subject() -> None:
    readme = Path(__file__).resolve().parents[1] / "README.md"
    text = readme.read_text(encoding="utf-8")
    table = text.split("## Affirmations et preuves", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in table.splitlines() if line.startswith("| ") and "---" not in line]
    body = rows[1:]
    assert {row.split("|")[1].strip() for row in body} >= SUBJECTS
    for row in body:
        proof = row.split("|")[3]
        assert any(mode in proof for mode in ("test", "synthétiques", "réel")), row
