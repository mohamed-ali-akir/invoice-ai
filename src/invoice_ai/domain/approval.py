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


def approvals_needed(flags: Iterable[str]) -> int:
    return 2 if any(True for _ in flags) else 1


def approval_complete(flags: Iterable[str], approvers: set[str], editors: set[str]) -> bool:
    """Assez d'approbateurs distincts, dont au moins un qui n'a pas touché à l'identité."""
    needed = approvals_needed(flags)
    return len(approvers) >= needed and any(a not in editors for a in approvers)
