"""Affirmations du README sur ce que le logiciel ne fait pas encore : vérifiées, pour que le
README change le jour où elles deviennent fausses."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from invoice_ai.cli import build_parser
from invoice_ai.worker import Worker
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


def test_factur_x_xml_is_refused_at_upload(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
) -> None:
    client, _ = app_parts
    xml = b'<?xml version="1.0"?><rsm:CrossIndustryInvoice/>'
    response = client.post("/api/documents", files=[("files", ("facture.xml", xml))])
    assert response.status_code == 415


def test_there_is_no_export_or_mailbox_command() -> None:
    parser = build_parser()
    commands = next(a for a in parser._actions if a.dest == "command").choices
    assert commands
    assert not {"export", "fec", "watch", "imap", "inbox"} & set(commands)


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
