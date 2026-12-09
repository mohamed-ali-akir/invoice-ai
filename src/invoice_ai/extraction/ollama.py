"""Client minimal de l'API Ollama (`/api/chat`) avec sortie structurée.

Ollama accepte dans `format` un schéma JSON : la génération est alors contrainte par une grammaire,
le modèle ne peut produire qu'un JSON conforme à ce schéma (types, champs, énumérations).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import httpx

DEFAULT_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen2.5:7b"


class OllamaError(RuntimeError):
    pass


@dataclass
class OllamaClient:
    base_url: str = field(
        default_factory=lambda: os.environ.get("INVOICE_AI_OLLAMA_URL", DEFAULT_URL)
    )
    model: str = field(default_factory=lambda: os.environ.get("INVOICE_AI_MODEL", DEFAULT_MODEL))
    timeout: float = 180.0
    num_ctx: int = 8192

    def chat(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        """Renvoie le contenu JSON (texte) de la réponse du modèle, contrainte par `schema`."""
        body = {
            "model": self.model,
            "messages": messages,
            "format": schema,
            "stream": False,
            # Température 0 : l'extraction doit être reproductible, pas créative.
            "options": {"temperature": 0, "num_ctx": self.num_ctx},
        }
        try:
            response = httpx.post(f"{self.base_url}/api/chat", json=body, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise OllamaError(f"Ollama injoignable sur {self.base_url} : {exc}") from exc
        if response.status_code != 200:
            raise OllamaError(f"Ollama a répondu {response.status_code} : {response.text[:300]}")
        content: str = response.json()["message"]["content"]
        return content

    def is_available(self) -> bool:
        try:
            response = httpx.get(f"{self.base_url}/api/tags", timeout=3)
        except httpx.HTTPError:
            return False
        names = {m["name"] for m in response.json().get("models", [])}
        return self.model in names
