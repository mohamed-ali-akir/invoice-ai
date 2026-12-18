"""Port d'extraction : ce que l'extracteur attend d'un modèle, quel que soit le fournisseur.

`LlmExtractor` ne connaît que `ChatClient` ; le service choisit l'adaptateur (Ollama par défaut,
Mistral sur configuration explicite) dans `invoice_ai.extraction.config`. Les pannes passagères
des adaptateurs sont toutes des `ModelError` : la file les retente sans savoir d'où elles viennent.
"""

from __future__ import annotations

import math
from typing import Any, ClassVar, Protocol, runtime_checkable


class ModelError(RuntimeError):
    """Panne passagère du modèle (injoignable, réponse illisible, erreur du serveur) : le
    document est remis en file. Le message ne recopie jamais la requête ni une clé."""


class ModelUnavailable(ModelError):
    """Le serveur du modèle n'a pas servi la requête (connexion refusée, 429, 502, 503, 504) : la
    panne ne vient pas du document, qui ne perd pas de tentative (O33). Un délai dépassé n'en est
    pas une : le modèle a peut-être reçu un document trop lourd, qui doit finir en échec."""


UNAVAILABLE_STATUSES = frozenset({502, 503, 504})
"""Réponses HTTP d'un serveur de modèle qui ne sert pas (passerelle, chargement, surcharge)."""


class ModelTimeout(ModelError):
    """Le modèle n'a pas répondu dans le délai : consomme une tentative (document trop lourd ?)."""


class ModelRateLimited(ModelUnavailable):
    """Quota dépassé (HTTP 429) ; `retry_after` en secondes si le serveur l'a indiqué."""

    def __init__(self, provider: str, retry_after: float | None) -> None:
        self.retry_after = retry_after
        wait = f" : réessayer dans {retry_after:g} s" if retry_after is not None else ""
        super().__init__(f"{provider} : quota dépassé (429){wait}")


def retry_after_seconds(value: str | None) -> float | None:
    """En-tête `Retry-After` en secondes ; une date HTTP ou une valeur illisible est ignorée."""
    try:
        seconds = float(value) if value is not None else None
    except ValueError:
        return None
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


class ChatClient(Protocol):
    def chat(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        """Contenu JSON (texte) de la réponse, contrainte par `schema`."""
        ...


@runtime_checkable
class ModelClient(ChatClient, Protocol):
    """Adaptateur complet, tel que le service l'utilise (sonde de santé, nom du modèle)."""

    model: str
    data_notice: ClassVar[str | None]
    """Avertissement affiché et journalisé quand les factures sortent du réseau du client."""

    def status(self) -> str: ...

    def is_available(self) -> bool: ...
