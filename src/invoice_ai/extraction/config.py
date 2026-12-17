"""Choix de l'adaptateur du port d'extraction, seulement par variables d'environnement.

- Rien de configuré, ou `INVOICE_AI_EXTRACTOR=ollama` : Ollama local, toujours.
- `INVOICE_AI_EXTRACTOR=mistral` et `INVOICE_AI_MISTRAL_API_KEY` : Mistral ; les factures sortent
  alors du réseau du client. Une clé seule ne suffit pas.

Aucun fichier (`.env` ou autre) n'est lu ici : l'environnement est passé par l'appelant.
"""

from __future__ import annotations

from collections.abc import Mapping

import httpx

from invoice_ai.extraction.mistral import DEFAULT_MODEL, MistralClient
from invoice_ai.extraction.ollama import OllamaClient
from invoice_ai.extraction.port import ModelClient

EXTRACTOR_VAR = "INVOICE_AI_EXTRACTOR"
MISTRAL_KEY_VAR = "INVOICE_AI_MISTRAL_API_KEY"
MISTRAL_MODEL_VAR = "INVOICE_AI_MISTRAL_MODEL"
CHOICES = ("ollama", "mistral")


def extractor_name(environ: Mapping[str, str]) -> str:
    """Nom de l'adaptateur choisi ; `ValueError` si la valeur est inconnue."""
    name = environ.get(EXTRACTOR_VAR, "").strip().lower() or "ollama"
    if name not in CHOICES:
        raise ValueError(f"{EXTRACTOR_VAR} inconnu : {name!r} (attendu : ollama ou mistral)")
    return name


def missing_key_message() -> str:
    return (
        f"{EXTRACTOR_VAR}=mistral mais {MISTRAL_KEY_VAR} est absente de l'environnement du "
        "service : la définir dans l'environnement (aucun fichier .env n'est lu), "
        f"ou retirer {EXTRACTOR_VAR} pour rester sur Ollama local"
    )


def model_client(
    environ: Mapping[str, str], transport: httpx.BaseTransport | None = None
) -> ModelClient:
    """Adaptateur configuré par `environ`. `transport` ne sert qu'aux tests (faux Mistral)."""
    if extractor_name(environ) == "ollama":
        return OllamaClient()
    key = environ.get(MISTRAL_KEY_VAR, "").strip()
    if not key:
        raise ValueError(missing_key_message())
    if not (key.isascii() and key.isprintable()):
        # Jamais la clé dans le message : il finit au journal et à l'écran.
        raise ValueError(
            f"{MISTRAL_KEY_VAR} contient un caractère non ASCII ou invisible : recopier la clé"
        )
    model = environ.get(MISTRAL_MODEL_VAR, "").strip() or DEFAULT_MODEL
    return MistralClient(api_key=key, model=model, transport=transport)
