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
