"""Concurrence (GRILLE.md, D4) : deux révisions simultanées, deux instances sur une base."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from invoice_ai.cli import main
from invoice_ai.storage.lock import InstanceLocked, instance_lock
from invoice_ai.synth.model import SynthInvoice
from invoice_ai.worker import Worker
from tests.test_api import app_parts, invoice, login, processed  # noqa: F401  (fixtures)


@pytest.mark.grille("D4", "revision_concurrente")
def test_second_of_two_concurrent_reviews_gets_409(
    app_parts: tuple[TestClient, Worker],  # noqa: F811
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    client, worker = app_parts
    _, path = invoice
    doc_id = processed(client, worker, path)
    url = f"/api/documents/{doc_id}/review"
    # Alice et Bob ouvrent la même facture : ils voient la même version.
    seen_by_alice = client.get(f"/api/documents/{doc_id}").json()["version"]
    seen_by_bob = seen_by_alice

    first = client.post(
        url, json={"values": {"invoice_number": "A-1"}, "approve": False, "version": seen_by_alice}
    )
    assert first.status_code == 200, first.text
    login(client, "bob")
    second = client.post(
        url, json={"values": {"invoice_number": "B-2"}, "approve": False, "version": seen_by_bob}
    )
    assert second.status_code == 409
    assert "modifiée" in second.json()["detail"]
    detail = client.get(f"/api/documents/{doc_id}").json()
    assert detail["invoice"]["invoice_number"] == "A-1", "la seconde n'écrase pas la première"
    assert detail["version"] == seen_by_alice + 1

    # Rechargée, la facture se corrige normalement ; le formulaire porte aussi la version.
    page = client.get(f"/documents/{doc_id}").text
    assert f'name="version" value="{detail["version"]}"' in page
    stale = client.post(
        f"/documents/{doc_id}/review",
        data={"invoice_number": "C-3", "action": "save", "version": str(seen_by_bob)},
        follow_redirects=False,
    )
    assert stale.status_code == 303 and "modifi" in stale.headers["location"]
    fresh = client.post(
        url,
        json={"values": {"invoice_number": "B-2"}, "approve": False, "version": detail["version"]},
    )
    assert fresh.status_code == 200


@pytest.mark.grille("D4", "seconde_instance")
def test_second_instance_on_the_same_data_refuses_to_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with instance_lock(tmp_path):
        with pytest.raises(InstanceLocked), instance_lock(tmp_path):
            pass
        assert main(["serve", "--data", str(tmp_path)]) == 1
        assert "déjà" in capsys.readouterr().err
    # Libéré à la sortie (et par le système si le processus meurt) : on peut repartir.
    with instance_lock(tmp_path):
        pass
