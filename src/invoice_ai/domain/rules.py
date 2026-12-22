"""Règles de validation métier, déterministes et indépendantes du LLM.

Chaque règle est une fonction `(Invoice, RuleContext) -> list[Issue]`. Une règle ne lève jamais
d'exception sur une donnée manquante : elle ne s'applique pas, ou elle signale le manque.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from stdnum import iban as std_iban
from stdnum import vatin
from stdnum.exceptions import InvalidComponent, ValidationError
from stdnum.fr import siren as fr_siren
from stdnum.fr import siret as fr_siret

from invoice_ai.domain.circuit import (
    PO_TOLERANCE,
    ApprovalLevels,
    Company,
    PurchaseOrder,
    name_key,
    names_conflict,
    sirens,
)
from invoice_ai.domain.circuit import compact as compact_id
from invoice_ai.domain.models import Invoice, Issue, LineItem, Party, Severity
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

OrderLookup = Callable[[str], PurchaseOrder | None]
"""Bon de commande importé portant ce numéro (comparé sans casse ni ponctuation)."""


@dataclass(frozen=True)
class RuleContext:
    today: date
    is_duplicate: DuplicateLookup | None = None
    known_ibans: IbanLookup | None = None
    similar_invoice: SimilarLookup | None = None
    other_vendor_ibans: IbanLookup | None = None
    """IBAN des factures approuvées des autres fournisseurs (ni même nom, ni même n° de TVA)."""
    max_age_days: int = 365
    auto_approve_max: Decimal | None = None
    """Au-delà de ce total, un humain regarde toujours, même si tout est juste."""
    approval_levels: ApprovalLevels = ()
    """Seuils de montant à plusieurs approbateurs ; le premier impose aussi un humain."""
    company: Company | None = None
    """Entreprise destinataire des factures ; sans elle, le destinataire n'est pas contrôlé."""
    purchase_order: OrderLookup | None = None
    """Bons de commande importés ; None tant qu'aucun fichier n'a été importé."""


Rule = Callable[[Invoice, RuleContext], list[Issue]]


RULE_CODES = frozenset(
    {
        "missing_field",
        "invoice_number_suspect",
        "total_mismatch",
        "total_unverified",
        "line_amount_mismatch",
        "line_sum_mismatch",
        "tax_rate_mismatch",
        "tax_amount_missing",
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
        "iban_of_other_vendor",
        "iban_like_other_vendor",
        "unusual_vat_rate",
        "amount_over_threshold",
        "vat_breakdown_mismatch",
        "not_an_invoice",
        "foreign_vat",
        "deposit_deducted_in_lines",
        "invoice_with_reference",
        "prepaid_unverified",
        "deposit_invoice_probable",
        "prepayment_with_deduction",
        "reverse_charge",
        "reverse_charge_possible",
        "credit_note",
        "credit_note_without_reference",
        "amount_due_mismatch",
        "invalid_siren",
        "invalid_siret",
        "siren_siret_mismatch",
        "vat_siren_mismatch",
        "missing_legal_mention",
        "recovery_fee_not_40",
        "missing_reform_mention",
        "vat_on_debits_goods",
        "wrong_customer",
        "customer_name_mismatch",
        "vendor_is_company",
        "po_unknown",
        "po_amount_mismatch",
        "po_partial",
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


def rounding_tolerance(inv: Invoice) -> Decimal:
    """TVA arrondie ligne par ligne (caisse, e-commerce) : l'écart à la TVA du total croît avec
    le nombre de lignes, d'au plus un demi-centime par ligne."""
    return max(TOLERANCE, Decimal("0.005") * len(inv.line_items))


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
    tax = inv.tax_amount if inv.tax_amount is not None else breakdown_tax(inv) or Decimal(0)
    base = inv.subtotal
    source = "HT"
    line_amounts = [line.amount for line in inv.line_items]
    lines_total = (
        sum((a for a in line_amounts if a is not None), Decimal(0))
        if line_amounts and all(a is not None for a in line_amounts)
        else None
    )
    bases = [line.base for line in inv.vat_breakdown]
    if base is None and bases and all(b is not None for b in bases):
        # Ticket ou facture de commerce : pas de « Total HT », mais un tableau de TVA complet.
        base = sum((b for b in bases if b is not None), Decimal(0))
        source = "somme des bases par taux"
    if base is None and lines_total is not None:
        base = lines_total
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
    # Débours du signe du TTC (avoir imprimé en négatif) ; ils peuvent être compris dans le HT.
    disbursements = (Decimal(-1) if inv.total < 0 else Decimal(1)) * (
        inv.disbursements or Decimal(0)
    )
    expected = base + tax + disbursements
    if (
        close(expected, inv.total)
        or after_subtotal(inv)
        or bool(disbursements and close(base + tax, inv.total))
    ):
        return []
    if (
        inv.subtotal is None
        and lines_total is not None
        and close(lines_total, inv.total - disbursements)
    ):
        return []  # lignes écrites en TTC
    read_tax = inv.tax_amount if inv.tax_amount is not None else breakdown_tax(inv)
    tax_text = f" + TVA {read_tax}" if read_tax is not None else " (pas de TVA lue)"
    return [
        _issue(
            "total_mismatch",
            "total",
            "error",
            f"{source} {base}{tax_text} = {expected}, mais le total lu est {inv.total}",
        )
    ]


def _line_rates(inv: Invoice, due: Decimal) -> set[Decimal]:
    """Taux de TVA que la facture porte. Un taux non lu se déduit de sa base et de sa TVA, ou des
    totaux (`due` : TTC hors débours) ; s'ils ne donnent aucun taux légal (plusieurs taux sans
    ventilation), tous sont possibles. Vide sur une facture sans TVA."""
    legal = {rate for rate in FRENCH_VAT_RATES if rate}
    rates = {vat.rate for vat in inv.vat_breakdown if vat.rate}
    unread = [(vat.base, vat.amount) for vat in inv.vat_breakdown if vat.rate is None]
    if inv.tax_rate:
        rates.add(inv.tax_rate)
        unread = []
    elif not inv.vat_breakdown and inv.subtotal is not None:
        unread = [(inv.subtotal, due - inv.subtotal)]
    for base, tax in unread:
        if base is None or tax is None:
            return rates | legal
        if tax:
            rates |= {r for r in legal | FOREIGN_VAT_RATES if close(base * r / 100, tax)} or legal
    return rates


FOREIGN_VAT_RATES = frozenset(Decimal(r) for r in range(16, 28))
"""Taux normaux des voisins européens (19 % en Allemagne, 21 % en Belgique… 27 % en Hongrie) :
reconnus seulement quand les totaux les donnent au centime."""


NET_PRICE_ROUNDING = Decimal("0.0025")
"""Part du brut au-delà de laquelle un écart n'est plus l'arrondi d'un prix remisé : c'est une autre
remise (« 5,5 % », la colonne Taux, lue pour « 5 % » sur 40 × 1,00)."""


def _rounded_unit(line: LineItem, amount: Decimal, factor: Decimal, expected: Decimal) -> bool:
    """Le montant est la quantité × un prix arrondi au centime, et redonne le calcul une fois
    divisé par `factor`, à un demi-centime près par unité (plus un pour la remise)."""
    if not line.quantity or line.unit_price is None:
        return False
    cents = amount / line.quantity * 100
    rounding = (abs(line.quantity) + 1) * Decimal("0.005")
    if line.discount:
        rounding = min(rounding, abs(line.quantity * line.unit_price) * NET_PRICE_ROUNDING)
    return cents == cents.to_integral_value() and abs(amount / factor - expected) <= rounding


def gross_line_rates(inv: Invoice) -> set[Decimal]:
    """Taux de TVA compris dans les montants des lignes : ceux de la facture si la somme des lignes
    vaut le TTC, aucun si les lignes sont en HT."""
    amounts = [item.amount for item in inv.line_items if item.amount is not None]
    if inv.total is None or len(amounts) < len(inv.line_items):
        return set()
    due = inv.total - (-1 if inv.total < 0 else 1) * (inv.disbursements or Decimal(0))
    summed = sum(amounts, Decimal(0))
    return _line_rates(inv, due) if close(summed, inv.total) or close(summed, due) else set()


def _line_incl_vat(
    line: LineItem, expected: Decimal, amount: Decimal, gross_rates: set[Decimal]
) -> bool:
    """Colonnes « PU HT » et « Total TTC » (Amazon Business, Manutan) : le montant de la ligne est
    le calcul HT × (1 + un taux de la facture), arrondi au total ou d'abord au prix unitaire
    (5 × 152,08, soit 138,25 + 10 %). Seulement les taux de la facture : à n'importe quel taux
    légal, un prix faux de 10 ou de 20 % tomberait juste."""
    adjusted = bool(line.discount or line.charge)
    return any(
        close(expected * factor, amount)
        or (not adjusted and _rounded_unit(line, amount, factor, expected))
        for factor in (1 + rate / 100 for rate in gross_rates)
    )


def line_gap(
    inv: Invoice, line: LineItem, gross_rates: set[Decimal] | None = None
) -> Decimal | None:
    """Quantité × prix − remise + frais, quand ce calcul contredit le montant lu ; None si la
    ligne tombe juste (en HT ou en TTC) ou s'il lui manque une valeur. `gross_rates` :
    `gross_line_rates(inv)`, à passer quand toutes les lignes sont contrôlées d'affilée."""
    if gross_rates is None:
        gross_rates = gross_line_rates(inv)
    if line.quantity is None or line.unit_price is None or line.amount is None:
        return None
    expected = (
        line.quantity * line.unit_price
        - (line.discount or Decimal(0))
        + (line.charge or Decimal(0))
    )
    if expected > 0 and line.amount < 0 and inv.document_type == "credit_note":
        # Avoir « 2 × 85,00 = -170,00 » : le signe porte sur le montant seul.
        expected = -expected
    if close(expected, line.amount) or _line_incl_vat(line, expected, line.amount, gross_rates):
        return None
    if line.discount and _rounded_unit(line, line.amount, Decimal(1), expected):
        return None  # remise appliquée au prix unitaire, arrondi avant la multiplication
    return expected


def lines_consistent(inv: Invoice, _: RuleContext) -> list[Issue]:
    issues = []
    gross_rates = gross_line_rates(inv)
    for i, line in enumerate(inv.line_items):
        expected = line_gap(inv, line, gross_rates)
        if expected is not None:
            minus = f" − remise {line.discount}" if line.discount is not None else ""
            minus += f" + frais {line.charge}" if line.charge is not None else ""
            issues.append(
                _issue(
                    "line_amount_mismatch",
                    f"line_items.{i}.amount",
                    "error",
                    f"ligne {i + 1} : {line.quantity} × {line.unit_price}{minus} = {expected}, "
                    f"montant lu {line.amount}",
                )
            )
    amounts = [line.amount for line in inv.line_items]
    if inv.subtotal is not None and amounts and all(a is not None for a in amounts):
        total_lines = sum((a for a in amounts if a is not None), Decimal(0))
        sign = Decimal(-1) if inv.subtotal < 0 else Decimal(1)
        discount = sign * (inv.discount or Decimal(0))
        charges = sign * (inv.charges or Decimal(0))
        disbursements = sign * (inv.disbursements or Decimal(0))
        computed = total_lines - discount + charges
        late = after_subtotal(inv)
        accepted = (
            close(computed, inv.subtotal)
            # Débours listés parmi les lignes : ils s'ajoutent à la somme sans faire partie du HT.
            or bool(disbursements and close(computed - disbursements, inv.subtotal))
            # Frais de port ou remise appliqués après le « Sous-total HT ».
            or bool(late and close(computed - late, inv.subtotal))
            # Lignes écrites en TTC (restaurant, hôtel, commerce) : leur somme est le TTC.
            or (inv.total is not None and close(total_lines, inv.total - disbursements))
            # Lignes en TTC qui comprennent la ligne de débours (taxe de séjour d'un hôtel).
            or bool(disbursements and inv.total is not None and close(total_lines, inv.total))
        )
        if not accepted:
            after = f" − remise {inv.discount}" if inv.discount is not None else ""
            after += f" + frais {inv.charges}" if inv.charges is not None else ""
            issues.append(
                _issue(
                    "line_sum_mismatch",
                    "subtotal",
                    "error",
                    f"somme des lignes {total_lines}{after} ≠ total HT {inv.subtotal}",
                )
            )
    return issues


def tax_amount_missing(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Taux de TVA non nul lu sans montant de TVA : l'écriture passerait la TVA en charge."""
    if (
        not inv.tax_rate
        or inv.tax_amount is not None
        or any(line.amount is not None for line in inv.vat_breakdown)
        or inv.reverse_charge
    ):
        return []
    return [
        _issue(
            "tax_amount_missing",
            "tax_amount",
            "warning",
            f"TVA à {inv.tax_rate} % sans montant lu : la TVA déductible serait perdue",
        )
    ]


def tax_rate_consistent(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Un seul taux pour toute la facture : sur une facture à plusieurs taux, c'est la ventilation
    qui est contrôlée, taux par taux."""
    if inv.tax_rate is None or inv.subtotal is None or inv.tax_amount is None:
        return []
    if len(inv.vat_breakdown) > 1:
        return []
    base = inv.subtotal + after_subtotal(inv)
    expected = (base * inv.tax_rate / 100).quantize(Decimal("0.01"))
    if close(expected, inv.tax_amount, rounding_tolerance(inv)):
        return []
    if inv.disbursements:  # débours compris dans le « Total HT » : hors TVA
        sign = Decimal(-1) if base < 0 else Decimal(1)
        net = base - sign * inv.disbursements
        if close((net * inv.tax_rate / 100).quantize(Decimal("0.01")), inv.tax_amount):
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
    if not vat.startswith("FR"):
        return []
    rates = [("tax_rate", inv.tax_rate)] + [
        (f"vat_breakdown.{i}.rate", line.rate) for i, line in enumerate(inv.vat_breakdown)
    ]
    return [
        _issue(
            "unusual_vat_rate",
            path,
            "warning",
            f"taux de {rate} % : ce n'est pas un taux de TVA français",
        )
        for path, rate in rates
        if rate is not None and rate not in FRENCH_VAT_RATES
    ]


def amount_under_threshold(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    """Au-delà du plafond d'approbation automatique, ou du premier seuil à plusieurs
    approbateurs, un humain approuve toujours."""
    limits = [threshold for threshold, _ in ctx.approval_levels]
    if ctx.auto_approve_max is not None:
        limits.append(ctx.auto_approve_max)
    if not limits or inv.total is None or inv.total <= min(limits):
        return []
    return [
        _issue(
            "amount_over_threshold",
            "total",
            "warning",
            f"total {inv.total} au-delà du seuil d'approbation seule ({min(limits)})",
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
    if inv.total is None or inv.total > 0 or inv.is_credit_note:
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


TOKEN_EDGE = r"\s:;,()"
"""Ce qui isole un jeton : blanc, « : », « ; », « , », parenthèses (ou le début, la fin)."""


def _copied_id(number: str, party_id: str) -> bool:
    """`party_id` (blancs tolérés à l'intérieur : « FR 61 710 562 620 ») figure dans `number`
    comme jeton isolé. Collé par « - », « / », « . » ou « _ » à d'autres caractères
    (« FA-710562620-01 »), c'est un vrai numéro bâti sur l'identifiant. Aucune liste de mots :
    les libellés réels (« Identifiant TVA : », « Tax ID: », « RCS Paris ») sont trop variés."""
    body = r"\s*".join(re.escape(ch) for ch in party_id)
    pattern = rf"(?:^|(?<=[{TOKEN_EDGE}])){body}(?=$|[{TOKEN_EDGE}])"
    return re.search(pattern, number, re.I) is not None


def _party_ids(inv: Invoice) -> set[str]:
    """N° de TVA, IBAN, SIREN et SIRET imprimés pour le fournisseur et le client, compactés ; le
    SIREN se lit aussi dans un n° de TVA français (FR + clé à 2 chiffres + SIREN)."""
    ids: set[str] = set()
    for party in (inv.vendor, inv.customer):
        for value in (party.vat_id, party.iban, party.siren, party.siret):
            key = _compact(value)
            if key is None or len(key) < 8:
                continue
            ids.add(key)
            if key.startswith("fr") and len(key) == 13 and key[4:].isdigit():
                ids.add(key[4:])
    return ids


def invoice_number_plausible(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Numéro de facture qui est en fait un autre identifiant : le modèle a recopié la ligne
    « N° TVA : FR61710562620 » faute de numéro lisible (inv-0050, eval-4). La valeur figure telle
    quelle dans le document, si bien que l'ancrage ne la signale pas. L'identifiant doit être
    recopié comme jeton isolé (blancs, « : », « ; », « , », parenthèses autour) : « TVA-2026-01 »
    ou « FA-710562620-01 » sont de vrais numéros."""
    number = inv.invoice_number
    if not number:
        return []
    if not any(_copied_id(number, party_id) for party_id in _party_ids(inv)):
        return []
    return [
        _issue(
            "invoice_number_suspect",
            "invoice_number",
            "error",
            f"numéro de facture « {number} » : c'est un autre identifiant (TVA, IBAN, SIRET…), "
            "le vrai numéro est peut-être illisible",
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


LOOKALIKE_EDITS = 2
"""Caractères changés au plus pour qu'un IBAN passe pour celui d'un autre fournisseur."""


def iban_not_borrowed(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    """IBAN d'un autre fournisseur, ou à deux caractères près : compte du fraudeur maquillé en
    compte connu, ou facture d'un fournisseur payée sur le compte d'un autre."""
    iban = _compact(inv.vendor.iban)
    if ctx.other_vendor_ibans is None or not iban:
        return []
    for other in sorted(ctx.other_vendor_ibans(inv) or ()):
        known = _compact(other)
        if known is None or len(known) != len(iban):
            continue
        edits = sum(a != b for a, b in zip(iban, known, strict=True))
        if edits == 0:
            return [
                _issue(
                    "iban_of_other_vendor",
                    "vendor.iban",
                    "error",
                    f"IBAN déjà payé à un autre fournisseur ({known}) : vérifier l'affacturage "
                    "ou appeler le fournisseur au numéro habituel",
                )
            ]
        if edits <= LOOKALIKE_EDITS:
            return [
                _issue(
                    "iban_like_other_vendor",
                    "vendor.iban",
                    "error",
                    f"IBAN à {edits} caractère(s) de celui d'un autre fournisseur ({known}) : "
                    "compte probablement maquillé",
                )
            ]
    return []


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


def vat_breakdown_consistent(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Ventilation par taux : chaque montant = base × taux ; somme des bases = HT ; somme des
    montants = TVA. Une ligne fausse est une erreur sur cette ligne."""
    issues: list[Issue] = []
    lines = inv.vat_breakdown
    for i, line in enumerate(lines):
        if line.base is None or line.rate is None or line.amount is None:
            continue
        expected = (line.base * line.rate / 100).quantize(Decimal("0.01"))
        if not close(expected, line.amount, rounding_tolerance(inv)):
            issues.append(
                _issue(
                    "vat_breakdown_mismatch",
                    f"vat_breakdown.{i}.amount",
                    "error",
                    f"TVA à {line.rate} % : {line.rate} % de {line.base} = {expected}, "
                    f"montant lu {line.amount}",
                )
            )
    bases = [line.base for line in lines]
    if lines and inv.subtotal is not None and all(b is not None for b in bases):
        total = sum((b for b in bases if b is not None), Decimal(0))
        # Le tableau de TVA peut comprendre le port ou la remise d'après le sous-total, et les
        # débours en ligne à 0 %.
        target = inv.subtotal + after_subtotal(inv)
        sign = Decimal(-1) if inv.subtotal < 0 else Decimal(1)
        disbursements = sign * (inv.disbursements or Decimal(0))
        if not close(total, target) and not (
            disbursements and close(total, target + disbursements)
        ):
            issues.append(
                _issue(
                    "vat_breakdown_mismatch",
                    "subtotal",
                    "error",
                    f"somme des bases par taux {total} ≠ total HT {inv.subtotal}",
                )
            )
    taxes = [line.amount for line in lines]
    if lines and inv.tax_amount is not None and all(a is not None for a in taxes):
        total = sum((a for a in taxes if a is not None), Decimal(0))
        if not close(total, inv.tax_amount):
            issues.append(
                _issue(
                    "vat_breakdown_mismatch",
                    "tax_amount",
                    "error",
                    f"somme des TVA par taux {total} ≠ TVA totale {inv.tax_amount}",
                )
            )
    return issues


def breakdown_tax(inv: Invoice) -> Decimal | None:
    """Somme des TVA par taux, quand la ventilation est complète : elle remplace une ligne
    « Total TVA » absente."""
    amounts = [line.amount for line in inv.vat_breakdown]
    if not amounts or any(a is None for a in amounts):
        return None
    return sum((a for a in amounts if a is not None), Decimal(0))


def is_reverse_charge(inv: Invoice) -> bool:
    """Mention d'autoliquidation, ou fournisseur d'un autre pays (UE : achat intracommunautaire ;
    hors UE : prestation de services, art. 283-2 du CGI) qui ne facture pas de TVA : l'acheteur
    français doit déclarer la TVA."""
    if inv.reverse_charge:
        return True
    prefix = (inv.vendor.vat_id or "").upper()[:2]
    no_vat = not (inv.tax_amount or breakdown_tax(inv)) and not inv.tax_rate
    foreign = len(prefix) == 2 and prefix.isalpha() and prefix != "FR"
    return foreign and no_vat


def outside_base(inv: Invoice) -> Decimal | None:
    """Débours écrits après le Total TTC (« Total TTC 1 200 / Débours 50 / Total à régler
    1 250 ») : HT + TVA = TTC lu et la TVA porte sur tout le HT, donc les débours ne sont pas dans
    le HT ; ils s'ajoutent au TTC pour la dette fournisseur. Débours compris dans le « Total HT » :
    la TVA porte sur le HT moins les débours. Renvoie le HT de l'écriture (frais ou remise de pied
    compris) quand les débours sont hors du TTC, sinon None."""
    if not inv.disbursements or inv.subtotal is None or inv.total is None:
        return None
    tax = inv.tax_amount if inv.tax_amount is not None else breakdown_tax(inv) or Decimal(0)
    sign = Decimal(-1) if inv.total < 0 else Decimal(1)
    disbursements = sign * inv.disbursements
    adjust = sign * ((inv.charges or Decimal(0)) - (inv.discount or Decimal(0)))
    bases = [inv.subtotal, inv.subtotal + adjust] if adjust else [inv.subtotal]
    base = next((b for b in bases if close(b + tax, inv.total)), None)
    if base is None:
        return None
    if inv.tax_rate:
        rate = inv.tax_rate / 100
        whole_base = close(base * rate, tax) and not close((base - disbursements) * rate, tax)
        return base if whole_base else None
    vat_bases = [line.base for line in inv.vat_breakdown]
    if vat_bases and all(b is not None for b in vat_bases):
        total_base = sum((b for b in vat_bases if b is not None), Decimal(0))
        whole_base = close(total_base, base) and not close(total_base, base - disbursements)
        return base if whole_base else None
    # Ni taux ni ventilation : le taux déduit de TVA / HT doit être un taux légal.
    if not base or base == disbursements:
        return None
    whole_base = _legal_rate(tax / base * 100) and not _legal_rate(
        tax / (base - disbursements) * 100
    )
    return base if whole_base else None


def disbursements_outside_total(inv: Invoice) -> bool:
    return outside_base(inv) is not None


def _legal_rate(rate: Decimal) -> bool:
    return any(abs(rate - legal) < Decimal("0.05") for legal in FRENCH_VAT_RATES if legal)


def after_subtotal(inv: Invoice) -> Decimal:
    """Frais (port, emballage) ou remise appliqués après le « Sous-total HT », sans second total
    HT : HT lu ± ces montants + TVA = TTC. Renvoie l'ajustement à ajouter au HT lu, du signe du
    TTC, ou 0 si le HT lu les comprend déjà."""
    if not (inv.charges or inv.discount) or inv.subtotal is None or inv.total is None:
        return Decimal(0)
    sign = Decimal(-1) if inv.total < 0 else Decimal(1)
    tax = inv.tax_amount if inv.tax_amount is not None else breakdown_tax(inv) or Decimal(0)
    reached = inv.subtotal + tax + sign * (inv.disbursements or Decimal(0))
    if close(reached, inv.total):
        return Decimal(0)
    charges = sign * (inv.charges or Decimal(0))
    discount = sign * (inv.discount or Decimal(0))
    for delta in (charges, -discount, charges - discount):
        if delta and close(reached + delta, inv.total):
            return delta
    return Decimal(0)


DEPOSIT_LINE = re.compile(
    r"\bacomptes?\b|\bdeposit\b|down\s*payment|(?<![dDlL]['’])\bavance\b", re.I
)
"""Ligne d'acompte ; « payable d'avance », « facturé à l'avance » n'en sont pas."""


def deposit_invoice_probable(inv: Invoice, _: RuleContext) -> list[Issue]:
    """« FACTURE » dont toutes les lignes sont des acomptes (« Acompte de 30 % sur devis … ») :
    facture d'acompte, à porter au 409, pas en charge. Un humain confirme le type."""
    if inv.document_type not in (None, "invoice"):
        return []
    lines = [line for line in inv.line_items if line.amount is not None]
    if not lines or any(line.amount is not None and line.amount <= 0 for line in lines):
        return []
    if not all(DEPOSIT_LINE.search(line.description or "") for line in lines):
        return []
    return [
        _issue(
            "deposit_invoice_probable",
            "document_type",
            "warning",
            "toutes les lignes sont des acomptes : facture d'acompte probable (compte 409), "
            "pas une charge",
        )
    ]


def prepayment_with_deduction(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Facture d'acompte qui déduit elle-même un acompte, ou dont le net à payer diffère du TTC :
    sans doute une facture de solde mal typée (charge et TVA perdues au 409)."""
    if inv.document_type != "prepayment":
        return []
    due_differs = (
        inv.amount_due is not None
        and inv.total is not None
        and not close(abs(inv.amount_due), abs(inv.total))
    )
    if not inv.prepaid and not due_differs:
        return []
    return [
        _issue(
            "prepayment_with_deduction",
            "document_type",
            "warning",
            "facture d'acompte qui déduit un acompte ou dont le net à payer diffère du TTC : "
            "facture de solde probable",
        )
    ]


def references_checked(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Facture qui renvoie à une autre sans acompte déduit dans les totaux : facture rectificative
    (la charge serait comptée deux fois) ou solde qui déduit l'acompte en HT, ligne négative
    (le 409 resterait ouvert, la charge et la TVA de l'acompte perdues). Un humain décide."""
    if inv.document_type not in (None, "invoice"):
        return []
    # Une ligne d'acompte négative reste signalée même si un acompte est aussi lu dans les
    # totaux : l'acompte serait déduit deux fois.
    issues = [
        _issue(
            "deposit_deducted_in_lines",
            f"line_items.{i}.amount",
            "warning",
            f"ligne {i + 1} : acompte déduit avant TVA ({line.amount}) ; l'acompte est au 409, "
            "l'écriture du solde est à faire à la main",
        )
        for i, line in enumerate(inv.line_items)
        if line.amount is not None
        and line.amount < 0
        and DEPOSIT_LINE.search(line.description or "")
    ]
    if inv.prepaid and inv.amount_due is None and not issues:
        issues.append(
            _issue(
                "prepaid_unverified",
                "prepaid",
                "warning",
                f"acompte {inv.prepaid} lu sans net à payer : rien ne le recoupe",
            )
        )
    if inv.discount and DEPOSIT_LINE.search(inv.discount_reason or ""):
        issues.append(
            _issue(
                "deposit_deducted_in_lines",
                "discount",
                "warning",
                f"remise « {inv.discount_reason} » de {inv.discount} : acompte déduit avant TVA ; "
                "l'acompte est au 409, l'écriture du solde est à faire à la main",
            )
        )
    # Facture qui renvoie à une autre et se dit déjà réglée en entier (« Annule et remplace
    # FA-42 », « Déjà réglé 1 200,00 ») : rectificative, pas un solde d'acompte.
    paid_in_full = bool(inv.prepaid and inv.total and abs(inv.prepaid) >= abs(inv.total))
    if inv.refers_to and (not inv.prepaid or paid_in_full) and not issues:
        issues.append(
            _issue(
                "invoice_with_reference",
                "refers_to",
                "warning",
                f"facture qui renvoie à {inv.refers_to} sans acompte déduit : rectificative ou "
                "solde, à vérifier pour ne pas compter la charge deux fois",
            )
        )
    return issues


def has_foreign_vat(inv: Invoice) -> bool:
    """Fournisseur identifié dans un autre pays (n° de TVA non français) qui facture de la TVA :
    cette TVA n'est pas déductible sur la déclaration française."""
    vat = (inv.vendor.vat_id or "").upper()
    prefix = vat[:2]
    tax = inv.tax_amount if inv.tax_amount is not None else breakdown_tax(inv)
    if FRENCH_VAT.search(vat):
        # Étiquette restée collée au numéro (« NUMRODETVAFR40… ») : le n° est français.
        return False
    return len(prefix) == 2 and prefix.isalpha() and prefix != "FR" and bool(tax)


FRENCH_VAT = re.compile(r"FR[0-9A-Z]{2}\d{9}$")


def foreign_vat(inv: Invoice, _: RuleContext) -> list[Issue]:
    if not has_foreign_vat(inv):
        return []
    return [
        _issue(
            "foreign_vat",
            "tax_amount",
            "info",
            f"TVA étrangère ({(inv.vendor.vat_id or '')[:2].upper()}) : non déductible en France, "
            "passée en charge à l'export ; elle se récupère, le cas échéant, auprès de ce pays",
        )
    ]


def not_an_invoice(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Pro forma, devis, bon de commande : rien à comptabiliser, un humain décide."""
    if inv.document_type != "other":
        return []
    return [
        _issue(
            "not_an_invoice",
            None,
            "warning",
            "pro forma, devis ou bon de commande : ce n'est pas une facture à comptabiliser",
        )
    ]


def reverse_charge_declared(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Autoliquidation : la TVA n'est pas sur la facture mais reste due ; l'écriture (4452 et
    445662) et la déclaration se font à la main."""
    if not is_reverse_charge(inv):
        return []
    return [
        _issue(
            "reverse_charge",
            None,
            "warning",
            "autoliquidation : TVA due par l'acheteur, à déclarer (4452 et 445662)",
        )
    ]


def reverse_charge_possible(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Fournisseur sans aucun identifiant français (ni SIREN, ni SIRET, ni n° de TVA FR), sans
    TVA facturée ni autoliquidation lue : souvent un fournisseur hors de France (logiciel SaaS
    américain) dont l'acheteur doit autoliquider la TVA (art. 283-2 du CGI). Un fournisseur
    français porte son SIREN ou son SIRET, mention obligatoire. En devise étrangère, l'export est
    refusé (conversion à la main) : le comptable traite alors aussi la TVA."""
    if is_reverse_charge(inv) or inv.document_type == "other" or not inv.total:
        return []
    if (inv.currency or "EUR") != "EUR":
        return []
    if inv.tax_amount or breakdown_tax(inv) or inv.tax_rate:
        return []
    vendor = inv.vendor
    if vendor.siren or vendor.siret or (vendor.vat_id or "").upper().startswith("FR"):
        return []
    return [
        _issue(
            "reverse_charge_possible",
            "reverse_charge",
            "warning",
            "fournisseur sans SIREN, SIRET ni n° de TVA français, et sans TVA facturée : "
            "fournisseur étranger probable, autoliquidation (4452 et 445662) à vérifier",
        )
    ]


def credit_note_confirmed(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Un avoir inverse l'écriture (la dette devient une créance) : un humain confirme, qu'il soit
    lu dans un XML ou par OCR."""
    if not inv.is_credit_note:
        return []
    return [_issue("credit_note", None, "warning", "avoir : montant à déduire, à confirmer")]


def credit_note_has_reference(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Un avoir doit citer la facture qu'il corrige (article 242 nonies A, annexe II du CGI)."""
    if not inv.is_credit_note or inv.refers_to:
        return []
    return [
        _issue(
            "credit_note_without_reference",
            "refers_to",
            "warning",
            "avoir sans référence à la facture d'origine",
        )
    ]


def amount_due_consistent(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Net à payer = TTC − acomptes déjà versés − retenue de garantie."""
    if inv.amount_due is None or inv.total is None:
        return []
    if inv.amount_due == 0 and inv.prepaid is None:
        return []  # facture payée (carte, en ligne, acquittée) : solde nul, laissée au 401
    sign = Decimal(-1) if inv.total < 0 else Decimal(1)
    prepaid = sign * (inv.prepaid or Decimal(0))
    retention = sign * (inv.retention or Decimal(0))
    expected = inv.total - prepaid - retention
    if disbursements_outside_total(inv):
        expected += sign * (inv.disbursements or Decimal(0))
    if close(expected, inv.amount_due):
        return []
    deposit = f" − acomptes {inv.prepaid}" if inv.prepaid is not None else ""
    deposit += f" − retenue {inv.retention}" if inv.retention is not None else ""
    return [
        _issue(
            "amount_due_mismatch",
            "amount_due",
            "error",
            f"TTC {inv.total}{deposit} = {expected}, mais le net à payer lu est {inv.amount_due}",
        )
    ]


def company_ids_valid(inv: Invoice, _: RuleContext) -> list[Issue]:
    """SIREN (9 chiffres) et SIRET (14 chiffres) : clé de Luhn (cas particulier des établissements
    de La Poste géré par `stdnum`) ; le SIRET commence par le SIREN ; le n° de TVA français
    contient le SIREN."""
    issues: list[Issue] = []
    for role, party in (("vendor", inv.vendor), ("customer", inv.customer)):
        siren, siret = party.siren, party.siret
        if siren is not None and not fr_siren.is_valid(siren):
            issues.append(
                _issue(
                    "invalid_siren",
                    f"{role}.siren",
                    "error",
                    f"SIREN {siren} : clé ou longueur fausse",
                )
            )
            siren = None
        if siret is not None and not fr_siret.is_valid(siret):
            issues.append(
                _issue(
                    "invalid_siret",
                    f"{role}.siret",
                    "error",
                    f"SIRET {siret} : clé ou longueur fausse",
                )
            )
            siret = None
        if siren and siret and not siret.startswith(siren):
            issues.append(
                _issue(
                    "siren_siret_mismatch",
                    f"{role}.siret",
                    "error",
                    f"SIRET {siret} : ne commence pas par le SIREN {siren}",
                )
            )
        known = siren or (siret[:9] if siret else None)
        vat = (party.vat_id or "").upper()
        french_vat = vat.startswith("FR") and len(vat) == 13 and vat[2:4].isdigit()
        if known and french_vat and vat[4:] != known:
            issues.append(
                _issue(
                    "vat_siren_mismatch",
                    f"{role}.vat_id",
                    "warning",
                    f"n° de TVA {vat} : ne correspond pas au SIREN {known}",
                )
            )
    return issues


def _french_vendor(inv: Invoice) -> bool:
    return (inv.vendor.vat_id or "").upper().startswith("FR") or bool(
        inv.vendor.siren or inv.vendor.siret
    )


def legal_mentions(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Mentions obligatoires d'une facture française entre professionnels (C. com. L441-9) :
    RCS, pénalités de retard, indemnité forfaitaire de 40 € (D441-5). Leur absence ne change pas
    la somme due : simple remarque. Une indemnité autre que 40 € est une anomalie."""
    if not _french_vendor(inv):
        return []
    issues: list[Issue] = []
    missing = [
        label
        for label, value in (
            ("RCS ou répertoire des métiers", inv.vendor.rcs),
            ("pénalités de retard", inv.late_penalty),
            ("indemnité forfaitaire pour frais de recouvrement", inv.recovery_fee),
            ("conditions d'escompte", inv.early_payment_discount),
        )
        if value is None
    ]
    if missing:
        issues.append(
            _issue(
                "missing_legal_mention",
                None,
                "info",
                "mentions légales absentes : " + ", ".join(missing),
            )
        )
    if inv.recovery_fee is not None and inv.recovery_fee != Decimal(40):
        issues.append(
            _issue(
                "recovery_fee_not_40",
                "recovery_fee",
                "warning",
                f"indemnité forfaitaire de {inv.recovery_fee} € : la loi la fixe à 40 €",
            )
        )
    return issues


def reform_mentions(inv: Invoice, _: RuleContext) -> list[Issue]:
    """Mentions ajoutées par la réforme de la facturation électronique : SIREN du client, adresse
    de livraison (si différente), catégorie d'opération, option pour la TVA sur les débits."""
    if not _french_vendor(inv):
        return []
    issues: list[Issue] = []
    customer_vat = (inv.customer.vat_id or "").upper()
    french_customer = not customer_vat or customer_vat.startswith("FR")
    missing = []
    if french_customer and not (inv.customer.siren or inv.customer.siret):
        missing.append("SIREN du client")
    if inv.operation_category is None:
        missing.append("catégorie d'opération (biens, services, mixte)")
    if inv.operation_category in ("goods", "mixed") and inv.delivery_address is None:
        missing.append("adresse de livraison")
    if missing:
        issues.append(
            _issue(
                "missing_reform_mention",
                None,
                "info",
                "mentions de la réforme absentes : " + ", ".join(missing),
            )
        )
    if inv.vat_on_debits and inv.operation_category == "goods":
        issues.append(
            _issue(
                "vat_on_debits_goods",
                "vat_on_debits",
                "warning",
                "option pour la TVA sur les débits sur une livraison de biens : elle ne vaut que "
                "pour les prestations de services",
            )
        )
    return issues


def _identifies(company: Company, party: Party) -> bool:
    vat = compact_id(party.vat_id)
    same_vat = bool(vat) and vat == compact_id(company.vat_id)
    return same_vat or bool(sirens(party.siren, party.siret, party.vat_id) & company.sirens)


def _has_ids(party: Party) -> bool:
    return bool(sirens(party.siren, party.siret, party.vat_id) or compact_id(party.vat_id))


def addressed_to_company(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    """La facture est adressée à l'entreprise paramétrée (O8) : SIREN, SIRET ou n° de TVA du
    client, sinon son nom. Une facture dont le fournisseur est l'entreprise elle-même trahit un
    fournisseur et un client intervertis."""
    company = ctx.company
    if company is None:
        return []
    issues: list[Issue] = []
    vendor_name = name_key(inv.vendor.name)
    if _identifies(company, inv.vendor) or (
        vendor_name is not None and vendor_name == name_key(company.name)
    ):
        issues.append(
            _issue(
                "vendor_is_company",
                "vendor.name",
                "error",
                "le fournisseur lu est votre entreprise : fournisseur et client intervertis ?",
            )
        )
    customer = inv.customer
    if _has_ids(customer):
        if not _identifies(company, customer):
            shown = customer.siren or customer.siret or customer.vat_id
            issues.append(
                _issue(
                    "wrong_customer",
                    "customer.siren" if customer.siren else "customer.vat_id",
                    "error",
                    f"facture adressée à {customer.name or 'une autre entreprise'} ({shown}), "
                    "pas à votre entreprise",
                )
            )
    elif names_conflict(customer.name, company.name):
        issues.append(
            _issue(
                "customer_name_mismatch",
                "customer.name",
                "warning",
                f"client « {customer.name} » : ce n'est pas le nom de votre entreprise "
                f"({company.name})",
            )
        )
    return issues


def purchase_order_matches(inv: Invoice, ctx: RuleContext) -> list[Issue]:
    """Rapprochement avec les bons de commande importés (O28) : le numéro existe (il peut être
    écrit dans une référence plus longue, « PO BC-002 ») et le TTC, en valeur absolue (un avoir
    est négatif), ne dépasse pas la commande de plus de 1 %. Une facture inférieure à la
    commande est une livraison partielle : simple information, les factures partielles ne sont
    pas cumulées. Sans fichier importé, ou sans n° sur la facture, rien à contrôler."""
    if ctx.purchase_order is None or not inv.purchase_order:
        return []
    order = ctx.purchase_order(inv.purchase_order)
    if order is None:
        return [
            _issue(
                "po_unknown",
                "purchase_order",
                "warning",
                f"bon de commande {inv.purchase_order} absent du fichier des commandes",
            )
        ]
    if inv.total is None:
        return []
    tolerance = max(TOLERANCE, abs(order.amount) * PO_TOLERANCE)
    gap = abs(inv.total) - abs(order.amount)
    if abs(gap) <= tolerance:
        return []
    if gap < 0:
        return [
            _issue(
                "po_partial",
                "total",
                "info",
                f"total {inv.total} pour la commande {order.number} de {order.amount} : "
                "facture partielle ?",
            )
        ]
    return [
        _issue(
            "po_amount_mismatch",
            "total",
            "error",
            f"total {inv.total} pour la commande {order.number} de {order.amount} "
            f"(écart toléré {tolerance.quantize(Decimal('0.01'))})",
        )
    ]


RULES: tuple[Rule, ...] = (
    required_fields,
    invoice_number_plausible,
    totals_consistent,
    lines_consistent,
    tax_rate_consistent,
    tax_amount_missing,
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
    iban_not_borrowed,
    not_near_duplicate,
    vat_breakdown_consistent,
    not_an_invoice,
    foreign_vat,
    references_checked,
    deposit_invoice_probable,
    prepayment_with_deduction,
    reverse_charge_declared,
    reverse_charge_possible,
    credit_note_confirmed,
    credit_note_has_reference,
    amount_due_consistent,
    company_ids_valid,
    legal_mentions,
    reform_mentions,
    addressed_to_company,
    purchase_order_matches,
)


def validate(inv: Invoice, ctx: RuleContext, rules: tuple[Rule, ...] = RULES) -> list[Issue]:
    return [issue for rule in rules for issue in rule(inv, ctx)]
