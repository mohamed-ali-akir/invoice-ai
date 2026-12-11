"""`invoice-ai doctor` (GRILLE.md, D5), sur des environnements fabriqués par le test."""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from invoice_ai.doctor import Environment, run_doctor
from invoice_ai.extraction.ollama import OllamaClient
from invoice_ai.ocr.settings import TesseractSettings

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
GIB = 1024**3
POINTS = {"tesseract", "modeles_ocr", "ollama", "modele", "droits", "disque", "horloge"}


class Usage:
    def __init__(self, free: int) -> None:
        self.free = free


def healthy(tmp_path: Path, **changes: Any) -> Environment:
    tessdata = tmp_path / "tessdata"
    tessdata.mkdir(parents=True, exist_ok=True)
    for lang in ("fra", "eng"):
        (tessdata / f"{lang}.traineddata").write_bytes(b"x")
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)

    def run(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, "tesseract 5.4.0\n", "")

    def get(url: str, **_: Any) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})

    env = Environment(
        data=data,
        tesseract=TesseractSettings(binary="tesseract", tessdata=tessdata, lang="fra+eng"),
        ollama=OllamaClient(base_url="http://localhost:11434", model="qwen2.5:7b"),
        now=lambda: NOW,
        run=run,
        http_get=get,
        disk_usage=lambda _: Usage(50 * GIB),
    )
    for key, value in changes.items():
        object.__setattr__(env, key, value)
    return env


@pytest.mark.grille("D5", "doctor_points")
def test_doctor_checks_every_point_and_says_what_is_wrong(tmp_path: Path) -> None:
    report = run_doctor(healthy(tmp_path))
    assert {c.name for c in report.checks} == POINTS
    assert report.ok and all(c.ok for c in report.checks), report.checks

    def broken(name: str, env: Environment) -> str:
        checks = {c.name: c for c in run_doctor(env).checks}
        assert not checks[name].ok, (name, checks[name])
        return checks[name].detail

    def no_binary(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(cmd[0])

    assert "introuvable" in broken("tesseract", healthy(tmp_path, run=no_binary))
    models = healthy(tmp_path / "b")
    (tmp_path / "b" / "tessdata" / "fra.traineddata").unlink()
    assert "fra" in broken("modeles_ocr", models)

    # Sans dossier configuré : les langues livrées avec Tesseract.
    def langs(output: str) -> Any:
        def run(cmd: Sequence[str], **_: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, output, "")

        return run

    bundled = TesseractSettings(binary="tesseract", tessdata=None, lang="fra+eng")
    listed = "List of available languages (3):\neng\nfra\nosd\n"
    ok = {
        c.name: c
        for c in run_doctor(healthy(tmp_path / "h", tesseract=bundled, run=langs(listed))).checks
    }
    assert ok["modeles_ocr"].ok
    only_eng = healthy(tmp_path / "i", tesseract=bundled, run=langs("eng\nosd\n"))
    assert "fra" in broken("modeles_ocr", only_eng)

    def down(url: str, **_: Any) -> httpx.Response:
        raise httpx.ConnectError("refusé")

    assert "injoignable" in broken("ollama", healthy(tmp_path / "c", http_get=down))

    def other_model(url: str, **_: Any) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "llama3:8b"}]})

    assert "ollama pull qwen2.5:7b" in broken(
        "modele", healthy(tmp_path / "d", http_get=other_model)
    )
    assert "Go" in broken("disque", healthy(tmp_path / "e", disk_usage=lambda _: Usage(GIB // 2)))

    env = healthy(tmp_path / "f")
    db = sqlite3.connect(env.data / "invoice-ai.sqlite3")
    future = (NOW + timedelta(hours=2)).isoformat(timespec="seconds")
    db.execute("CREATE TABLE documents (updated_at TEXT)")
    db.execute("INSERT INTO documents VALUES (?)", (future,))
    db.commit()
    db.close()
    assert "retard" in broken("horloge", env)
    assert "horloge" in broken(
        "horloge", healthy(tmp_path / "g", now=lambda: datetime(2001, 1, 1, tzinfo=UTC))
    )


@pytest.mark.grille("D5", "doctor_code_sortie")
def test_doctor_exit_code_is_non_zero_only_when_something_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from invoice_ai import cli

    env = healthy(tmp_path)
    monkeypatch.setattr(cli, "doctor_environment", lambda args: env)
    assert cli.main(["doctor", "--data", str(env.data)]) == 0
    assert "tout est prêt" in capsys.readouterr().out

    # Peu d'espace (sous 5 Go) : avertissement, pas blocage.
    object.__setattr__(env, "disk_usage", lambda _: Usage(3 * GIB))
    assert cli.main(["doctor", "--data", str(env.data)]) == 0
    assert "attention" in capsys.readouterr().out

    def down(url: str, **_: Any) -> httpx.Response:
        raise httpx.ConnectError("refusé")

    object.__setattr__(env, "http_get", down)
    assert cli.main(["doctor", "--data", str(env.data)]) == 1
    out = capsys.readouterr().out
    assert "BLOQUANT" in out and "ollama" in out
