"""Client minimal de l'API Ollama (`/api/chat`) avec sortie structurée.

Ollama accepte dans `format` un schéma JSON : la génération est alors contrainte par une grammaire,
le modèle ne peut produire qu'un JSON conforme à ce schéma (types, champs, énumérations).
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx

from invoice_ai.extraction.port import (
    UNAVAILABLE_STATUSES,
    ModelError,
    ModelRateLimited,
    ModelTimeout,
    ModelUnavailable,
    retry_after_seconds,
)

DEFAULT_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen2.5:7b"
SEED = 42
"""Graine fixe : avec la température 0, le même texte donne la même extraction (B4)."""


OllamaError = ModelError
"""Ancien nom de l'erreur passagère d'Ollama : c'est celle du port, commune aux adaptateurs."""


def check_url(url: str) -> str:
    """Le texte des factures part vers cette adresse : en clair (`http`), seulement vers la machine
    elle-même ou un service du même réseau Docker (nom sans point, comme `ollama`). Toute autre
    adresse exige `https` (O19)."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme == "https" and host:
        return url
    if parts.scheme != "http" or not host:
        raise ValueError(f"INVOICE_AI_OLLAMA_URL invalide : {url!r} (http:// ou https:// attendu)")
    if host == "localhost" or ("." not in host and ":" not in host):
        return url
    try:
        if ipaddress.ip_address(host).is_loopback:
            return url
    except ValueError:
        pass
    raise ValueError(
        f"INVOICE_AI_OLLAMA_URL {url!r} : un serveur distant doit être joint en https, "
        "le texte des factures ne circule pas en clair sur le réseau"
    )


def _with_tag(name: str) -> str:
    """Nom Ollama complet : sans étiquette, Ollama sert le modèle sous `:latest`."""
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def served(model: str, names: set[str]) -> bool:
    """`model` figure parmi les modèles servis, l'étiquette implicite `:latest` comprise."""
    return _with_tag(model) in {_with_tag(n) for n in names}


@dataclass
class OllamaClient:
    base_url: str = field(
        default_factory=lambda: os.environ.get("INVOICE_AI_OLLAMA_URL", DEFAULT_URL)
    )
    model: str = field(default_factory=lambda: os.environ.get("INVOICE_AI_MODEL", DEFAULT_MODEL))
    timeout: float = 180.0
    num_ctx: int = 8192
    data_notice: ClassVar[str | None] = None
    """Ollama tourne chez le client : les factures ne sortent pas de son réseau."""

    def __post_init__(self) -> None:
        self.base_url = check_url(self.base_url.rstrip("/"))

    def chat(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        """Renvoie le contenu JSON (texte) de la réponse du modèle, contrainte par `schema`."""
        body = {
            "model": self.model,
            "messages": messages,
            "format": schema,
            "stream": False,
            # Température 0 et graine fixe : l'extraction doit être reproductible, pas créative.
            "options": {"temperature": 0, "seed": SEED, "num_ctx": self.num_ctx},
        }
        try:
            response = httpx.post(f"{self.base_url}/api/chat", json=body, timeout=self.timeout)
        except (httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # Pas de connexion du tout (hôte muet, pare-feu, veille) : une panne, pas le document.
            raise ModelUnavailable(f"Ollama injoignable sur {self.base_url} : {exc}") from exc
        except httpx.TimeoutException as exc:
            raise ModelTimeout(
                f"Ollama injoignable sur {self.base_url} : délai de {self.timeout:g} s dépassé"
            ) from exc
        except httpx.TransportError as exc:
            raise ModelUnavailable(f"Ollama injoignable sur {self.base_url} : {exc}") from exc
        except httpx.HTTPError as exc:
            raise OllamaError(f"Ollama injoignable sur {self.base_url} : {exc}") from exc
        if response.status_code == 429:
            retry_after = retry_after_seconds(response.headers.get("retry-after"))
            raise ModelRateLimited("Ollama", retry_after)
        if response.status_code in UNAVAILABLE_STATUSES:
            raise ModelUnavailable(
                f"Ollama indisponible sur {self.base_url} ({response.status_code})"
            )
        if response.status_code != 200:
            # Le corps peut recopier la requête (texte de la facture) : jamais dans le message.
            raise OllamaError(f"Ollama a répondu {response.status_code}")
        try:
            content = response.json()["message"]["content"]
        except (ValueError, KeyError, TypeError) as exc:
            raise OllamaError(
                f"réponse d'Ollama illisible ({len(response.content)} octets)"
            ) from exc
        if not isinstance(content, str):
            raise OllamaError("réponse d'Ollama sans texte")
        return content

    def status(self) -> str:
        """« ok », ou la raison pour laquelle le modèle ne peut pas servir."""
        try:
            response = httpx.get(f"{self.base_url}/api/tags", timeout=3)
            if response.status_code != 200:
                return f"Ollama répond {response.status_code} à {self.base_url}"
            names = {m["name"] for m in response.json().get("models", [])}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return f"Ollama injoignable à {self.base_url}"
        return "ok" if served(self.model, names) else f"modèle absent : ollama pull {self.model}"

    def is_available(self) -> bool:
        try:
            response = httpx.get(f"{self.base_url}/api/tags", timeout=3)
            if response.status_code != 200:
                return False
            names = {m["name"] for m in response.json().get("models", [])}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return False
        return served(self.model, names)
