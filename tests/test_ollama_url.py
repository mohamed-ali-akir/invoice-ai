"""Adresse d'Ollama (GRILLE.md, C5) : pas de texte de facture en clair sur le réseau."""

from __future__ import annotations

import pytest

from invoice_ai.cli import main
from invoice_ai.extraction.ollama import OllamaClient


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:11434",
        "http://127.0.0.1:11434/",
        "http://[::1]:11434",
        "http://ollama:11434",  # service du même réseau Docker
        "https://ollama.example.fr",
        "https://10.0.0.5:11434",
    ],
)
def test_local_or_encrypted_addresses_are_accepted(url: str) -> None:
    assert OllamaClient(base_url=url).base_url == url.rstrip("/")


@pytest.mark.grille("C5", "url_http_distante")
@pytest.mark.parametrize(
    "url",
    [
        "http://ollama.example.fr:11434",
        "http://192.168.1.20:11434",
        "http://10.0.0.5:11434",
        "http://[2001:db8::1]:11434",
        "ftp://localhost",
        "localhost:11434",
        "http://",
    ],
)
def test_remote_plain_http_or_odd_addresses_are_refused(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="INVOICE_AI_OLLAMA_URL"):
        OllamaClient(base_url=url)
    monkeypatch.setenv("INVOICE_AI_OLLAMA_URL", url)
    with pytest.raises(ValueError, match="INVOICE_AI_OLLAMA_URL"):
        OllamaClient()


def test_serve_refuses_to_start_with_a_remote_http_model(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("INVOICE_AI_OLLAMA_URL", "http://192.168.1.20:11434")
    assert main(["serve", "--data", str(tmp_path)]) == 1
    assert "https" in capsys.readouterr().err
