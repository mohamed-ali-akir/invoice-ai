"""Révision complète (GRILLE.md, A6) : lignes et client modifiables, relance d'un échec,
pagination, recherche et dates affichées en Europe/Paris."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from invoice_ai.storage.db import Store
from invoice_ai.synth.model import SynthInvoice
from invoice_ai.worker import Worker
from tests.test_api import app_parts, invoice, login, processed  # noqa: F401  (fixtures)


def store_of(client: TestClient) -> Store:
    return cast(Store, cast(FastAPI, client.app).state.store)


def codes(client: TestClient, doc_id: int) -> set[str]:
    return {i["code"] for i in client.get(f"/api/documents/{doc_id}").json()["issues"]}


@pytest.mark.grille("A6", "lignes_client_modifiables")
def test_customer_and_lines_are_editable_and_rules_are_replayed(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    client, worker = app_parts
    _, path = invoice
    doc_id = processed(client, worker, path)
    page = client.get(f"/documents/{doc_id}").text
    for name in ("customer.name", "customer.vat_id", "customer.siren"):
        assert f'name="{name}"' in page
    for attr in ("description", "quantity", "unit_price", "amount"):
        assert f'name="line_items.0.{attr}"' in page
    assert "line_sum_mismatch" not in codes(client, doc_id)
    line = client.get(f"/api/documents/{doc_id}").json()["invoice"]["line_items"][0]
    good_amount = line["amount"]
    broken = format(Decimal(good_amount) + 100, "f")

    response = client.post(
        f"/documents/{doc_id}/review",
        data={
            "customer.name": "Client Corrigé SA",
            "customer.vat_id": "fr40303265045",
            "customer.siren": "303265045",
            "line_items.0.description": "Désignation corrigée",
            "line_items.0.amount": broken,
            "action": "save",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303 and "error" not in response.headers["location"]
    detail = client.get(f"/api/documents/{doc_id}").json()
    customer = detail["invoice"]["customer"]
    assert customer["name"] == "Client Corrigé SA"
    assert customer["vat_id"] == "FR40303265045"
    assert customer["siren"] == "303265045"
    assert detail["invoice"]["line_items"][0]["description"] == "Désignation corrigée"
    assert Decimal(detail["invoice"]["line_items"][0]["amount"]) == Decimal(broken)
    assert {"line_sum_mismatch", "line_amount_mismatch"} <= codes(client, doc_id)
    corrected = {c["field"] for c in detail["corrections"]}
    assert {"customer.siren", "line_items.0.amount", "line_items.0.description"} <= corrected

    # La ligne remise juste : les deux contrôles disparaissent.
    response = client.post(
        f"/api/documents/{doc_id}/review",
        json={"values": {"line_items.0.amount": good_amount}, "approve": False},
    )
    assert response.status_code == 200, response.text
    assert not {"line_sum_mismatch", "line_amount_mismatch"} & codes(client, doc_id)

    # Quantité et prix unitaire se corrigent aussi, et sont recontrôlés.
    response = client.post(
        f"/api/documents/{doc_id}/review",
        json={
            "values": {"line_items.0.quantity": "999", "line_items.0.unit_price": "1"},
            "approve": False,
        },
    )
    assert response.status_code == 200
    assert "line_amount_mismatch" in codes(client, doc_id)


@pytest.mark.grille("A6", "lignes_client_modifiables")
def test_unknown_line_or_bad_amount_is_refused(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    client, worker = app_parts
    doc_id = processed(client, worker, invoice[1])
    url = f"/api/documents/{doc_id}/review"
    for values in (
        {"line_items.99.amount": "1"},
        {"line_items.0.discount": "1"},
        {"line_items.x.amount": "1"},
        {"line_items.0.amount": "douze"},
        # Relecture du diff : vider une ligne ferait taire ses contrôles.
        {"line_items.0.amount": ""},
        {"line_items.0.quantity": " "},
        {"line_items.0.unit_price": ""},
        {"line_items.².amount": "1"},
        {"line_items." + "9" * 5000 + ".amount": "1"},
        {"line_items.0.amount": "NaN"},
        {"line_items.0.quantity": "1e999999999"},
        {"line_items.0.unit_price": "-Infinity"},
        {"total": "Infinity"},
    ):
        response = client.post(url, json={"values": values, "approve": False})
        assert response.status_code == 422, values
    assert client.get(f"/api/documents/{doc_id}").json()["corrections"] == []


@pytest.mark.grille("A6", "pagination_recherche_fuseau")
def test_absurd_page_numbers_are_refused_not_crashing(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
) -> None:
    client, _ = app_parts
    for url in ("/?page=" + "9" * 30, "/api/documents?page=9223372036854775808", "/review?page=0"):
        assert client.get(url).status_code == 422, url


def failed_document(client: TestClient, path: Path) -> int:
    store = store_of(client)
    with path.open("rb") as f:
        doc_id = int(client.post("/api/documents", files=[("files", ("f.pdf", f))]).json()[0]["id"])
    for _ in range(3):
        claimed = store.claim_next()
        assert claimed is not None and claimed.id == doc_id
        store.retry_or_fail(doc_id, "Ollama injoignable")
    row = store.get(doc_id)
    assert row is not None and row.status == "failed" and row.attempts == 3
    return doc_id


@pytest.mark.grille("A6", "relancer_echec")
def test_failed_document_can_be_relaunched(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    client, worker = app_parts
    doc_id = failed_document(client, invoice[1])
    page = client.get(f"/documents/{doc_id}").text
    assert f'action="/documents/{doc_id}/retry"' in page and "Relancer" in page

    # Un autre site ne peut pas relancer (contrôle d'origine commun aux formulaires).
    attack = client.post(
        f"/documents/{doc_id}/retry",
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert attack.status_code == 403
    client.cookies.clear()
    anonymous = client.post(f"/api/documents/{doc_id}/retry")
    assert anonymous.status_code == 401
    login(client, "bob")
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "failed"

    response = client.post(f"/documents/{doc_id}/retry", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == f"/documents/{doc_id}"
    store = store_of(client)
    row = store.get(doc_id)
    assert row is not None
    assert (row.status, row.attempts, row.error) == ("queued", 0, None)
    assert any(
        e["action"] == "requeued" and "bob" in (e["detail"] or "") for e in store.events(doc_id)
    )
    assert worker.process_one()
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "needs_review"


@pytest.mark.grille("A6", "relancer_echec")
def test_relaunch_is_refused_unless_the_document_failed(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, worker = app_parts
    doc_id = processed(client, worker, invoice[1])
    response = client.post(f"/api/documents/{doc_id}/retry")
    assert response.status_code == 409
    assert "Relancer" not in client.get(f"/documents/{doc_id}").text
    form = client.post(f"/documents/{doc_id}/retry", follow_redirects=False)
    assert form.status_code == 409
    assert client.post("/api/documents/9999/retry").status_code == 404
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "needs_review"

    other = tmp_path / "autre.pdf"
    other.write_bytes(b"%PDF-1 autre facture")
    failed = failed_document(client, other)
    ok = client.post(f"/api/documents/{failed}/retry")
    assert ok.status_code == 200 and ok.json()["status"] == "queued"
    assert client.post(f"/api/documents/{failed}/retry").status_code == 409


def add_documents(store: Store, folder: Path, count: int) -> list[int]:
    folder.mkdir(parents=True, exist_ok=True)
    ids = []
    for n in range(count):
        source = folder / f"lot-{n:02d}.pdf"
        source.write_bytes(f"%PDF-1 lot {n}".encode())
        row, _ = store.add_document(source, folder / "files")
        ids.append(row.id)
    return ids


@pytest.mark.grille("A6", "pagination_recherche_fuseau")
def test_document_list_is_paginated_with_a_bounded_size(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, _ = app_parts
    store = store_of(client)
    ids = add_documents(store, tmp_path / "lot", 25)
    newest_first = sorted([*ids, 1], reverse=True)

    first = client.get("/api/documents", params={"size": 10})
    assert first.status_code == 200
    assert [d["id"] for d in first.json()] == newest_first[:10]
    assert first.headers["x-total-count"] == "26"
    third = client.get("/api/documents", params={"size": 10, "page": 3})
    assert [d["id"] for d in third.json()] == newest_first[20:]
    assert client.get("/api/documents", params={"size": 10, "page": 9}).json() == []
    for bad in ({"size": 0}, {"size": 201}, {"page": 0}):
        assert client.get("/api/documents", params=bad).status_code == 422

    html_page = client.get("/", params={"size": 10, "page": 2}).text
    assert "Page 2 / 3" in html_page
    assert "page=1" in html_page and "page=3" in html_page
    assert "lot-14.pdf" in html_page and "lot-05.pdf" in html_page
    assert "lot-15.pdf" not in html_page and "lot-04.pdf" not in html_page
    assert client.get("/", params={"size": 500}).status_code == 422


@pytest.mark.grille("A6", "pagination_recherche_fuseau")
def test_review_queue_searches_vendor_and_invoice_number(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, worker = app_parts
    inv, path = invoice
    doc_id = processed(client, worker, path)
    store = store_of(client)
    add_documents(store, tmp_path / "lot", 3)

    by_number = client.get("/api/documents", params={"q": inv.invoice_number})
    assert [d["id"] for d in by_number.json()] == [doc_id]
    # Le fournisseur, sans casse ni ponctuation : la facture et l'ancienne déjà approuvée.
    vendor = inv.vendor.name.upper().replace(" ", "  ")
    by_vendor = client.get("/api/documents", params={"q": vendor})
    assert sorted(d["id"] for d in by_vendor.json()) == [1, doc_id]
    assert client.get("/api/documents", params={"q": "introuvable-zz"}).json() == []
    assert client.get("/api/documents", params={"q": "%"}).json() == []

    queue = client.get("/review", params={"q": inv.invoice_number}).text
    assert f'href="/documents/{doc_id}"' in queue
    assert 'name="q"' in queue
    assert client.get("/review", params={"q": "introuvable-zz"}).text.count("ouvrir") == 0


@pytest.mark.grille("A6", "pagination_recherche_fuseau")
def test_dates_are_shown_in_paris_time(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    client, worker = app_parts
    doc_id = processed(client, worker, invoice[1])
    store = store_of(client)
    with store.connect() as db:
        db.execute(
            "UPDATE documents SET updated_at = '2026-12-31T23:30:00+00:00' WHERE id = ?",
            (doc_id,),
        )
        db.execute(
            "UPDATE documents SET updated_at = '2026-07-14T10:00:00+00:00' WHERE id = 1",
        )
    queue = client.get("/review").text
    assert "01/01/2027 00:30" in queue and "2026-12-31" not in queue
    everything = client.get("/").text
    assert "14/07/2026 12:00" in everything  # heure d'été : UTC+2
    page = client.get(f"/documents/{doc_id}").text
    assert "+00:00" not in page
