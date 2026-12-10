"""Règles de validation métier, déterministes et indépendantes du LLM.

Chaque règle est une fonction `(Invoice, RuleContext) -> list[Issue]`. Une règle ne lève jamais
d'exception sur une donnée manquante : elle ne s'applique pas, ou elle signale le manque.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from stdnum import iban as std_iban
from stdnum import vatin
from stdnum.exceptions import InvalidComponent, ValidationError

from invoice_ai.domain.models import Invoice, Issue, Severity
from invoice_ai.domain.normalize import ISO_CURRENCIES

TOLERANCE = Decimal("0.02")
"""Écart toléré sur une somme : les arrondis ligne à ligne peuvent décaler d'un ou deux centimes."""

DuplicateLookup = Callable[[str, str], bool]
"""(nom du fournisseur, numéro de facture) → True si déjà reçue."""

IbanLookup = Callable[[Invoice], frozenset[str] | None]
"""IBAN des factures déjà approuvées de ce fournisseur ; None s'il n'en a aucune."""

SimilarLookup = Callable[[Invoice], str | None]
"""Description d'une facture déjà reçue du même fournisseur, même total, date proche, autre
numéro ; None s'il n'y en a pas."""


@dataclass(frozen=True)
class RuleContext:
    today: date
    is_duplicate: DuplicateLookup | None = None
    known_ibans: IbanLookup | None = None
    similar_invoice: SimilarLookup | None = None
    max_age_days: int = 365
    auto_approve_max: Decimal | None = None
    """Au-delà de ce total, un humain regarde toujours, même si tout est juste."""


Rule = Callable[[Invoice, RuleContext], list[Issue]]


RULE_CODES = frozenset(
    {
        "missing_field",
        "total_mismatch",
        "total_unverified",
        "line_amount_mismatch",
        "line_sum_mismatch",
        "tax_rate_mismatch",
        "invalid_vat",
        "unverifiable_vat",
        "invalid_iban",
        "date_in_future",
        "date_too_old",
        "due_before_issue",
        "due_far",
        "unknown_currency",
        "non_positive_total",
        "same_party",
        "duplicate",
        "new_vendor_iban",
        "iban_changed",
        "possible_duplicate",
        "unusual_vat_rate",
        "amount_over_threshold",
    }
)
"""Codes produits par les règles : ils dépendent seulement de la facture (et du registre des
doublons), donc on peut les recalculer après une correction humaine. Les autres signaux (ancrage,
OCR, étiquettes) décrivent la lecture du document et ne se recalculent pas."""


def _issue(code: str, field: str | None, severity: Severity, message: str) -> Issue:
    if code not in RULE_CODES:
        raise ValueError(f"code de règle non déclaré dans RULE_CODES : {code}")
    return Issue(code=code, field=field, severity=severity, message=message)


def close(a: Decimal, b: Decimal, tolerance: Decimal = TOLERANCE) -> bool:
    return abs(a - b) <= tolerance


def required_fields(inv: Invoice, _: RuleContext) -> list[Issue]:
    values = {
        "invoice_number": inv.invoice_number,
        "invoice_date": inv.invoice_date,
        "vendor.name": inv.vendor.name,
        "currency": inv.currency,
        "total": inv.total,
    }
    return [
        _issue("missing_field", path, "error", f"champ obligatoire absent : {path}")
        for path, value in values.items()
        if value is None
    ]


def totals_consistent(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Recoupe le total avec ce qui est disponible : HT + TVA, HT seul, ou somme des lignes.

    Sans ligne de TVA, le total doit égaler le HT (facture sans taxe). Sans aucun élément pour le
    recouper, le total n'est pas vérifiable : un champ principal non recoupé part en révision.
    """
    if inv.total is None:
        return []
    tax = inv.tax_amount if inv.tax_amount is not None else Decimal(0)
    base = inv.subtotal
    source = "HT"
    line_amounts = [line.amount for line in inv.line_items]
    if base is None and line_amounts and all(a is not None for a in line_amounts):
        base = sum((a for a in line_amounts if a is not None), Decimal(0))
        source = "somme des lignes"
    if base is None:
        return [
            _issue(
                "total_unverified",
                "total",
                "warning",
                "ni total HT ni lignes complètes : le total ne peut pas être recoupé",
            )
        ]
    expected = base + tax
    if close(expected, inv.total):
        return []
    tax_text = f" + TVA {inv.tax_amount}" if inv.tax_amount is not None else " (pas de TVA lue)"
    return [
        _issue(
            "total_mismatch",
            "total",
            "error",
            f"{source} {base}{tax_text} = {expected}, mais le total lu est {inv.total}",
        )
    ]


def lines_consistent(inv: Invoice, _: RuleContext) -> list[Issue]:
    issues = []
    for i, line in enumerate(inv.line_items):
        if line.quantity is None or line.unit_price is None or line.amount is None:
            continue
        expected = line.quantity * line.unit_price
        if not close(expected, line.amount):
            issues.append(
                _issue(
                    "line_amount_mismatch",
                    f"line_items.{i}.amount",
                    "error",
                    f"ligne {i + 1} : {line.quantity} × {line.unit_price} = {expected}, "
                    f"montant lu {line.amount}",
                )
            )
    amounts = [line.amount for line in inv.line_items]
    if inv.subtotal is not None and amounts and all(a is not None for a in amounts):
        total_lines = sum((a for a in amounts if a is not None), Decimal(0))
        if not close(total_lines, inv.subtotal):
            issues.append(
                _issue(
                    "line_sum_mismatch",
                    "subtotal",
                    "error",
                    f"somme des lignes {total_lines} ≠ total HT {inv.subtotal}",
                )
            )
    return issues


def tax_rate_consistent(inv: Invoice, _: RuleContext) -> list[Issue]:
    if inv.tax_rate is None or inv.subtotal is None or inv.tax_amount is None:
        return []
    expected = (inv.subtotal * inv.tax_rate / 100).quantize(Decimal("0.01"))
    if close(expected, inv.tax_amount):
        return []
    return [
        _issue(
            "tax_rate_mismatch",
            "tax_amount",
            "warning",
            f"{inv.tax_rate} % de {inv.subtotal} = {expected}, mais la TVA lue est {inv.tax_amount}",
        )
    ]


FRENCH_VAT_RATES = frozenset(
    Decimal(r) for r in ("0", "20", "10", "5.5", "2.1", "8.5", "1.75", "1.05", "13", "0.9")
)
"""Taux légaux : métropole (20 ; 10 ; 5,5 ; 2,1), DOM (8,5 ; 1,75 ; 1,05), Corse (13 ; 0,9)."""


def tax_rate_legal(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Un fournisseur français applique un taux légal français ; un autre taux trahit une erreur
    de lecture ou une facture fabriquée."""
    vat = (inv.vendor.vat_id or "").replace(" ", "").upper()
    if inv.tax_rate is None or not vat.startswith("FR") or inv.tax_rate in FRENCH_VAT_RATES:
        return []
    return [
        _issue(
            "unusual_vat_rate",
            "tax_rate",
            "warning",
            f"taux de {inv.tax_rate} % : ce n'est pas un taux de TVA français",
        )
    ]


def amount_under_threshold(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    if ctx.auto_approve_max is None or inv.total is None or inv.total <= ctx.auto_approve_max:
        return []
    return [
        _issue(
            "amount_over_threshold",
            "total",
            "warning",
            f"total {inv.total} au-delà du seuil d'approbation seule ({ctx.auto_approve_max})",
        )
    ]


def vat_id_valid(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Contrôle la clé du n° de TVA selon son préfixe pays (UE, Royaume-Uni, Suisse, Norvège…).

    Préfixe que la bibliothèque ne sait pas contrôler (`US…`) : simple remarque, pas une erreur.
    """
    vat = inv.vendor.vat_id
    if vat is None:
        return []
    try:
        vatin.validate(vat)
    except InvalidComponent:
        return [
            _issue(
                "unverifiable_vat",
                "vendor.vat_id",
                "info",
                f"n° de TVA {vat} : pays sans contrôle de clé disponible",
            )
        ]
    except ValidationError as exc:
        return [
            _issue(
                "invalid_vat",
                "vendor.vat_id",
                "error",
                f"n° de TVA {vat} invalide ({type(exc).__name__}) : clé ou format faux",
            )
        ]
    return []


def iban_valid(inv: Invoice, _: RuleContext) -> list[Issue]:
    account = inv.vendor.iban
    if account is None:
        return []
    try:
        std_iban.validate(account)
    except ValidationError as exc:
        return [
            _issue(
                "invalid_iban",
                "vendor.iban",
                "error",
                f"IBAN {account} invalide ({type(exc).__name__}) : clé de contrôle fausse",
            )
        ]
    return []


def dates_plausible(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    issues = []
    issued = inv.invoice_date
    if issued is not None:
        if issued > ctx.today + timedelta(days=1):
            issues.append(
                _issue("date_in_future", "invoice_date", "error", f"date {issued} dans le futur")
            )
        elif issued < ctx.today - timedelta(days=ctx.max_age_days):
            issues.append(
                _issue(
                    "date_too_old",
                    "invoice_date",
                    "warning",
                    f"date {issued} de plus de {ctx.max_age_days} jours",
                )
            )
    if issued is not None and inv.due_date is not None:
        if inv.due_date < issued:
            issues.append(
                _issue(
                    "due_before_issue",
                    "due_date",
                    "error",
                    f"échéance {inv.due_date} avant la date d'émission {issued}",
                )
            )
        elif inv.due_date > issued + timedelta(days=180):
            issues.append(
                _issue("due_far", "due_date", "warning", f"échéance {inv.due_date} à plus de 180 j")
            )
    return issues


def currency_known(inv: Invoice, _: RuleContext) -> list[Issue]:
    if inv.currency is None or inv.currency in ISO_CURRENCIES:
        return []
    return [_issue("unknown_currency", "currency", "error", f"devise inconnue : {inv.currency}")]


def total_positive(inv: Invoice, _: RuleContext) -> list[Issue]:
    if inv.total is None or inv.total > 0:
        return []
    return [_issue("non_positive_total", "total", "warning", f"total {inv.total} ≤ 0 (avoir ?)")]


def distinct_parties(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Fournisseur et client identiques : l'un des deux a été mal lu."""
    vendor, customer = _compact(inv.vendor.name), _compact(inv.customer.name)
    if vendor is None or vendor != customer:
        return []
    return [
        _issue(
            "same_party",
            "vendor.name",
            "error",
            f"fournisseur et client portent le même nom ({inv.vendor.name})",
        )
    ]


def _compact(text: str | None) -> str | None:
    if not text:
        return None
    return "".join(ch for ch in text.casefold() if ch.isalnum()) or None


def not_duplicate(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    if ctx.is_duplicate is None or not inv.vendor.name or not inv.invoice_number:
        return []
    if not ctx.is_duplicate(inv.vendor.name, inv.invoice_number):
        return []
    return [
        _issue(
            "duplicate",
            "invoice_number",
            "error",
            f"facture {inv.invoice_number} de {inv.vendor.name} déjà reçue",
        )
    ]


def bank_details_known(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    """Fraude au changement de RIB : un IBAN jamais payé à ce fournisseur ne passe pas seul."""
    iban = _compact(inv.vendor.iban)
    if ctx.known_ibans is None or not iban:
        return []
    known = ctx.known_ibans(inv)
    if not known:
        return [
            _issue(
                "new_vendor_iban",
                "vendor.iban",
                "warning",
                f"premier IBAN connu pour {inv.vendor.name or 'ce fournisseur'} : "
                "le confirmer par un autre canal avant le premier paiement",
            )
        ]
    if iban in {_compact(k) for k in known}:
        return []
    return [
        _issue(
            "iban_changed",
            "vendor.iban",
            "error",
            f"IBAN différent de ceux déjà payés à {inv.vendor.name or 'ce fournisseur'} "
            f"({', '.join(sorted(known))}) : appeler le fournisseur au numéro habituel",
        )
    ]


def not_near_duplicate(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    """Même facture renvoyée sous un autre numéro (« FAC-001-B ») : même total, date proche."""
    if ctx.similar_invoice is None:
        return []
    other = ctx.similar_invoice(inv)
    if other is None:
        return []
    return [
        _issue(
            "possible_duplicate",
            "total",
            "warning",
            f"même fournisseur et même total qu'une facture déjà reçue : {other}",
        )
    ]


RULES: tuple[Rule, ...] = (
    required_fields,
    totals_consistent,
    lines_consistent,
    tax_rate_consistent,
    tax_rate_legal,
    amount_under_threshold,
    vat_id_valid,
    iban_valid,
    dates_plausible,
    currency_known,
    total_positive,
    distinct_parties,
    not_duplicate,
    bank_details_known,
    not_near_duplicate,
)


def validate(inv: Invoice, ctx: RuleContext, rules: tuple[Rule, ...] = RULES) -> list[Issue]:
    return [issue for rule in rules for issue in rule(inv, ctx)]
