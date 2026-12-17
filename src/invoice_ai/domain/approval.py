"""Qui doit approuver : une personne en temps normal, deux dès qu'un signe de fraude est apparu.

Les signes sont cumulés sur toute la vie du document : corriger le nom du fournisseur pour faire
disparaître `iban_changed` ne fait pas disparaître le besoin d'une seconde personne. Une
correction à la main de l'identité du fournisseur est elle-même un signe (fraude interne).
"""

from __future__ import annotations

from collections.abc import Iterable

from invoice_ai.domain.models import Issue

SENSITIVE_CODES = frozenset(
    {
        "iban_changed",
        "new_vendor_iban",
        "hidden_text",
        "text_layer_mismatch",
        "duplicate",
        "possible_duplicate",
    }
)
"""Motifs qui exposent à un paiement détourné ou payé deux fois."""

IDENTITY_FIELDS = frozenset({"vendor.name", "vendor.vat_id", "vendor.iban"})
"""Champs qui désignent à qui l'argent part."""


def fraud_flags(issues: Iterable[Issue], corrected_fields: Iterable[str] = ()) -> frozenset[str]:
    flags = {i.code for i in issues if i.code in SENSITIVE_CODES}
    flags |= {f"corrigé:{f}" for f in corrected_fields if f in IDENTITY_FIELDS}
    return frozenset(flags)


LEVEL_FLAG = "seuil:"
"""Marque d'un seuil de montant franchi (`seuil:3` : trois approbateurs distincts). Comme les
signes de fraude, elle reste acquise : baisser le total à la main ne la retire pas."""


def level_flags(required: int) -> frozenset[str]:
    """Marque du nombre d'approbateurs exigé par le montant (aucune s'il en faut un seul)."""
    return frozenset({f"{LEVEL_FLAG}{required}"}) if required > 1 else frozenset()


def approvals_needed(flags: Iterable[str]) -> int:
    """Deux approbateurs sur tout signe de fraude ; davantage si un seuil de montant l'exige."""
    needed = 1
    for flag in flags:
        count = flag.removeprefix(LEVEL_FLAG)
        if count != flag and count.isascii() and count.isdigit():
            needed = max(needed, int(count))
        else:
            needed = max(needed, 2)
    return needed


def approval_complete(flags: Iterable[str], approvers: set[str], editors: set[str]) -> bool:
    """Assez d'approbateurs distincts, dont au moins un qui n'a pas touché à l'identité."""
    needed = approvals_needed(flags)
    return len(approvers) >= needed and any(a not in editors for a in approvers)
