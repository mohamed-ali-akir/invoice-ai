"""Adaptateur Mistral (API de chat, sortie JSON contrainte par schéma), en option.

Même port que le client Ollama : mêmes messages, même schéma, même `RawInvoice` validée par
l'extracteur, mêmes erreurs passagères. Activé seulement par `INVOICE_AI_EXTRACTOR=mistral` (voir
`invoice_ai.extraction.config`) : le texte des factures part alors chez Mistral AI.

La clé n'est jamais recopiée : ni dans `repr`, ni dans un message d'erreur (le corps des réponses
d'erreur n'est pas relu).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

import httpx

from invoice_ai.extraction.port import (
    UNAVAILABLE_STATUSES,
    ModelError,
    ModelRateLimited,
    ModelTimeout,
    ModelUnavailable,
    retry_after_seconds,
)

API_URL = "https://api.mistral.ai/v1"
DEFAULT_MODEL = "mistral-small-latest"
NOTICE = (
    "Extraction par Mistral (api.mistral.ai) : les factures sortent du réseau du client, "
    "leur texte est envoyé à Mistral AI"
)


@dataclass
class MistralClient:
    api_key: str = field(repr=False)
    model: str = DEFAULT_MODEL
    base_url: str = API_URL
    timeout: float = 120.0
    transport: httpx.BaseTransport | None = field(default=None, repr=False)
    """Transport injectable : les tests passent un `httpx.MockTransport`, jamais le réseau."""
    data_notice: ClassVar[str | None] = NOTICE

    def _http(self, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            transport=self.transport,
            timeout=timeout,
            headers={"Authorization": f"Bearer {self.api_key}"},
        )

    def chat(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        body = {
            "model": self.model,
            "messages": messages,
            # Température 0 et graine fixe : l'extraction doit être reproductible.
            "temperature": 0,
            "random_seed": 0,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "raw_invoice", "schema": schema, "strict": True},
            },
        }
        try:
            with self._http(self.timeout) as http:
                response = http.post("/chat/completions", json=body)
        except (httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ModelUnavailable(f"Mistral injoignable ({type(exc).__name__})") from None
        except httpx.TimeoutException as exc:
            raise ModelTimeout(f"Mistral : délai de {self.timeout:g} s dépassé") from exc
        except httpx.TransportError as exc:
            raise ModelUnavailable(f"Mistral injoignable ({type(exc).__name__})") from None
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise ModelError(f"Mistral injoignable ({type(exc).__name__})") from None
        if response.status_code == 429:
            retry_after = retry_after_seconds(response.headers.get("retry-after"))
            raise ModelRateLimited("Mistral", retry_after)
        if response.status_code in UNAVAILABLE_STATUSES:
            raise ModelUnavailable(f"Mistral indisponible ({response.status_code})")
        if response.status_code != 200:
            # Le corps peut recopier la requête (texte de la facture) : jamais dans le message.
            raise ModelError(f"Mistral a répondu {response.status_code}")
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ModelError(
                f"réponse de Mistral illisible ({len(response.content)} octets)"
            ) from exc
        if not isinstance(content, str):
            raise ModelError("réponse de Mistral sans texte")
        return content

    def status(self) -> str:
        """« ok », ou la raison pour laquelle Mistral ne peut pas servir (sans la clé)."""
        try:
            with self._http(3) as http:
                response = http.get("/models")
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            return f"Mistral injoignable ({type(exc).__name__})"
        if response.status_code in (401, 403):
            return "clé Mistral refusée (INVOICE_AI_MISTRAL_API_KEY)"
        if response.status_code != 200:
            return f"Mistral répond {response.status_code}"
        return "ok"

    def is_available(self) -> bool:
        return self.status() == "ok"
