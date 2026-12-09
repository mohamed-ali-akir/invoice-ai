"""Décision finale pour une facture : approuvée automatiquement ou envoyée en révision humaine."""

from __future__ import annotations

from dataclasses import dataclass

from invoice_ai.domain.models import Issue, Status

BLOCKING = ("error", "warning")


@dataclass(frozen=True)
class Decision:
    status: Status
    reasons: tuple[Issue, ...]
    """Problèmes qui empêchent l'approbation automatique (vide si approuvée)."""


def decide(issues: list[Issue]) -> Decision:
    """Politique prudente : le moindre doute (erreur ou avertissement) part en révision.

    Une facture n'est approuvée seule que si aucune règle ne signale d'erreur ni d'incertitude.
    """
    blocking = tuple(issue for issue in issues if issue.severity in BLOCKING)
    return Decision(status="needs_review" if blocking else "approved", reasons=blocking)
