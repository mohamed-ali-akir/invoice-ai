"""Inventaire des routes (GRILLE.md, C1) : aucune route ouverte par erreur.

Le test énumère toutes les routes de l'application : une route ajoutée plus tard sans
authentification le fait échouer, sans qu'il faille penser à écrire un test pour elle.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from invoice_ai.synth.model import SynthInvoice
from invoice_ai.worker import Worker
from tests.test_api import app_parts, invoice, login  # noqa: F401  (fixtures pytest)

PUBLIC_ROUTES = {("GET", "/login"), ("POST", "/login"), ("GET", "/health")}
"""Seules routes servies sans session. Liste fermée, recopiée de GRILLE.md (C1)."""

REFUSED = {401, 403}
EVIL = {"Origin": "https://evil.example"}


def app_routes(client: TestClient) -> set[tuple[str, str]]:
    app = client.app
    assert isinstance(app, FastAPI)
    found = set()
    for route in app.routes:
        assert isinstance(route, Route), f"route d'un type non inventorié : {route!r}"
        for method in route.methods or ():
            if method != "HEAD":
                found.add((method, route.path))
    return found


def concrete(path: str) -> str:
    """Remplace chaque paramètre de chemin par une valeur plausible."""
    return re.sub(r"\{[^}]+\}", "1", path)


def refused_without_session(response_status: int, location: str) -> bool:
    if response_status in REFUSED:
        return True
    return response_status == 303 and location.startswith("/login")


@pytest.mark.grille("C1", "inventaire_routes")
def test_every_route_needs_a_session_except_the_public_list(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    client, _ = app_parts
    routes = app_routes(client)
    assert routes >= PUBLIC_ROUTES, "une route publique attendue a disparu"
    assert len(routes) > len(PUBLIC_ROUTES), "inventaire vide : le test ne vérifierait rien"

    client.cookies.clear()
    for method, path in sorted(routes - PUBLIC_ROUTES):
        response = client.request(method, concrete(path), follow_redirects=False)
        location = response.headers.get("location", "")
        assert refused_without_session(response.status_code, location), (
            f"{method} {path} répond {response.status_code} sans session"
        )

    for method, path in PUBLIC_ROUTES:
        response = client.request(method, path, follow_redirects=False)
        assert response.status_code not in REFUSED, f"{method} {path} devrait être public"

    # Interfaces de documentation automatique : fermées.
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404

    # Écritures avec session mais depuis une autre origine : toutes refusées (CSRF).
    login(client, "alice")
    for method, path in sorted(r for r in routes if r[0] != "GET" and r != ("POST", "/login")):
        response = client.request(method, concrete(path), headers=EVIL, follow_redirects=False)
        assert response.status_code == 403, f"{method} {path} accepte une autre origine"


WRITE_ROLES = {
    ("POST", "/login"): None,
    ("POST", "/logout"): "reviewer",
    ("POST", "/upload"): "reviewer",
    ("POST", "/api/documents"): "reviewer",
    ("POST", "/api/documents/{document_id}/review"): "approver",
    ("POST", "/documents/{document_id}/review"): "approver",
    ("POST", "/api/documents/{document_id}/retry"): "reviewer",
    ("POST", "/documents/{document_id}/retry"): "reviewer",
    ("POST", "/api/documents/{document_id}/reject"): "approver",
    ("POST", "/documents/{document_id}/reject"): "approver",
    ("POST", "/api/vendors/import"): "approver",
    ("POST", "/api/purchase-orders/import"): "approver",
}
"""Rôle minimal de chaque route d'écriture (« approver » : seulement pour approuver, rejeter ou
importer un fichier de fournisseurs ou de commandes ; refus d'un réviseur vérifié dans
`tests/test_validation_a5.py`). Une route d'écriture ajoutée sans entrée ici fait échouer le
test."""


def test_write_routes_have_a_declared_role_and_approval_needs_an_approver(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    client, worker = app_parts
    writes = {r for r in app_routes(client) if r[0] != "GET"}
    assert writes == set(WRITE_ROLES), "route d'écriture sans rôle déclaré"

    _, path = invoice
    with path.open("rb") as f:
        doc_id = client.post("/api/documents", files=[("files", ("f.pdf", f))]).json()[0]["id"]
    assert worker.process_one()
    login(client, "bob")  # reviewer
    api = client.post(f"/api/documents/{doc_id}/review", json={"values": {}, "approve": True})
    assert api.status_code == 403
    form = client.post(
        f"/documents/{doc_id}/review", data={"action": "approve"}, follow_redirects=False
    )
    assert form.status_code == 303 and "approbateur" in form.headers["location"].replace("%20", " ")
    detail = client.get(f"/api/documents/{doc_id}").json()
    assert detail["status"] != "approved"


def test_logout_requires_a_session(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
) -> None:
    client, _ = app_parts
    client.cookies.clear()
    response = client.post("/logout", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login?next=")


def metrics_client(tmp_path: Path, token: str | None) -> TestClient:
    from invoice_ai.api.app import AppConfig, create_app
    from invoice_ai.ocr.loader import load_document_with_images
    from invoice_ai.storage.db import Store
    from tests.helpers import OracleExtractor

    store = Store(tmp_path / "db.sqlite3")
    worker = Worker(
        store=store, loader=load_document_with_images, extractor=OracleExtractor(), model="fake"
    )
    config = AppConfig(
        store=store,
        files_dir=tmp_path / "files",
        worker=worker,
        background_workers=0,
        allowed_hosts=("testserver",),
        metrics_token=token,
    )
    return TestClient(create_app(config))


def test_metrics_need_the_configured_bearer_token(tmp_path: Path) -> None:
    token = "jeton-de-supervision-assez-long"
    client = metrics_client(tmp_path, token)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer faux"}).status_code == 401
    ok = client.get("/metrics", headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200
    assert 'invoice_ai_documents{status="queued"} 0' in ok.text
    # Sans jeton configuré, la route reste fermée, même avec un jeton quelconque.
    closed = metrics_client(tmp_path / "sans", None)
    assert closed.get("/metrics", headers={"Authorization": "Bearer x"}).status_code == 403
