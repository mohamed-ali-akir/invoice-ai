"""Export comptable des factures approuvées : CSV paramétrable et fichier des écritures
comptables (FEC, article A47 A-1 du livre des procédures fiscales).

Fonctions pures : elles reçoivent des factures et rendent du texte. Le choix des factures (jamais
une non approuvée, jamais deux fois sans le demander) est fait par le stockage et la CLI.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from invoice_ai.domain.models import Invoice, Party
from invoice_ai.domain.rules import (
    TOLERANCE,
    after_subtotal,
    breakdown_tax,
    has_foreign_vat,
    is_reverse_charge,
    outside_base,
)

FEC_COLUMNS = (
    "JournalCode",
    "JournalLib",
    "EcritureNum",
    "EcritureDate",
    "CompteNum",
    "CompteLib",
    "CompAuxNum",
    "CompAuxLib",
    "PieceRef",
    "PieceDate",
    "EcritureLib",
    "Debit",
    "Credit",
    "EcritureLet",
    "DateLet",
    "ValidDate",
    "Montantdevise",
    "Idevise",
)
"""Les 18 colonnes du FEC, dans l'ordre imposé."""

FEC_SEPARATORS = ("|", "\t")
FORMULA_START = ("=", "+", "-", "@")
PLAIN_NUMBER = re.compile(r"-?[0-9]+([.,][0-9]+)?")
"""Un montant négatif (avoir) commence par « - » mais n'est pas une formule : il reste un nombre."""
ZERO = Decimal("0.00")


class ExportError(ValueError):
    """Facture ou réglage qui ne permet pas un export juste : rien n'est écrit."""


@dataclass(frozen=True)
class ExportSettings:
    journal_code: str = "HA"
    journal_label: str = "Achats"
    expense_account: str = "607000"
    expense_label: str = "Achats de marchandises"
    vat_account: str = "445660"
    vat_label: str = "TVA déductible"
    supplier_account: str = "401000"
    supplier_label: str = "Fournisseurs"
    prepayment_account: str = "409100"
    prepayment_label: str = "Fournisseurs - avances et acomptes versés"
    rounding_charge_account: str = "658000"
    rounding_income_account: str = "758000"
    rounding_label: str = "Écarts d'arrondi"
    disbursement_label: str = "Débours (hors TVA)"
    supplier_prefix: str = "F"
    """Préfixe du compte auxiliaire fournisseur (`F` + nom réduit)."""
    separator: str = "|"

    def __post_init__(self) -> None:
        if self.separator not in FEC_SEPARATORS:
            raise ExportError("séparateur du FEC : barre verticale ou tabulation seulement")


@dataclass(frozen=True)
class Entry:
    """Une ligne d'écriture : un compte, un montant au débit ou au crédit."""

    account: str
    account_label: str
    debit: Decimal
    credit: Decimal
    label: str
    auxiliary: str = ""
    auxiliary_label: str = ""


def _amounts(inv: Invoice) -> tuple[Decimal, Decimal, Decimal]:
    """(HT, TVA, TTC) signés. Sans ligne de TVA (franchise en base, exonération), la TVA vaut
    la somme de la ventilation, sinon 0 ; sans HT, HT = TTC − TVA."""
    if inv.total is None:
        raise ExportError(f"facture {inv.invoice_number} : montant manquant (TTC)")
    if inv.document_type == "other":
        raise ExportError(f"document {inv.invoice_number} : pas une facture (pro forma, devis)")
    if is_reverse_charge(inv):
        raise ExportError(
            f"facture {inv.invoice_number} : autoliquidation, TVA due (4452 et 445662) "
            "à saisir à la main"
        )
    tax = inv.tax_amount if inv.tax_amount is not None else breakdown_tax(inv) or ZERO
    extra = (-1 if inv.total < 0 else 1) * (inv.disbursements or ZERO)  # du signe du TTC
    base = outside_base(inv)
    if base is not None:  # débours écrits après le Total TTC : dus en plus du TTC lu
        total, subtotal = inv.total + extra, base
    else:
        total = inv.total
        subtotal = inv.subtotal if inv.subtotal is not None else total - tax - extra
        subtotal += after_subtotal(inv)  # port ou remise appliqués après le « Sous-total HT »
        if extra and abs(subtotal + tax + extra - total) > TOLERANCE >= abs(subtotal + tax - total):
            subtotal -= extra  # débours compris dans le « Total HT » : passés à part
    if abs(subtotal + tax + extra - total) > TOLERANCE:
        raise ExportError(f"facture {inv.invoice_number} : HT + TVA ≠ TTC, écriture déséquilibrée")
    sign = _sign(inv)
    # Arrondis au centime avant l'écart : un XML à 3 décimales donne une écriture équilibrée.
    return (
        (sign * subtotal).quantize(ZERO),
        (sign * tax).quantize(ZERO),
        (sign * total).quantize(ZERO),
    )


def _sign(inv: Invoice) -> int:
    """−1 pour un avoir écrit en montants positifs (cas normal d'un XML 381) : il se passe en
    sens inverse d'une facture."""
    return -1 if inv.is_credit_note and (inv.total or 0) > 0 else 1


def _vat_parts(inv: Invoice, tax: Decimal) -> list[tuple[Decimal | None, Decimal]]:
    """(taux, montant) de TVA à passer : un par taux quand la ventilation est complète et tombe
    juste à l'arrondi près (l'écart va sur la plus grosse ligne), sinon une seule ligne au taux
    lu."""
    lines = inv.vat_breakdown
    sign = -1 if tax < 0 else 1
    amounts = [line.amount for line in lines]
    if len(lines) > 1 and all(a is not None for a in amounts):
        parts = [(line.rate, sign * abs(line.amount or ZERO)) for line in lines]
        gap = tax - sum((amount for _, amount in parts), ZERO)
        if abs(gap) <= TOLERANCE:
            largest = max(range(len(parts)), key=lambda i: abs(parts[i][1]))
            rate, amount = parts[largest]
            parts[largest] = (rate, amount + gap)
            return [part for part in parts if part[1] != 0]
    rate = (
        inv.tax_rate if inv.tax_rate is not None else (lines[0].rate if len(lines) == 1 else None)
    )
    return [(rate, tax)]


def _side(value: Decimal, debit_when_positive: bool) -> tuple[Decimal, Decimal]:
    """(débit, crédit) : un montant négatif (avoir) passe de l'autre côté."""
    size = abs(value).quantize(ZERO)
    if (value >= 0) == debit_when_positive:
        return size, ZERO
    return ZERO, size


def _rate_text(rate: Decimal | None) -> str:
    if rate is None:
        return "taux non lu"
    return f"{rate.normalize():f}".replace(".", ",") + " %"


AUXILIARY_LENGTH = 17
DIGEST_LENGTH = 5


def auxiliary_account(settings: ExportSettings, party: Party) -> str:
    """Compte auxiliaire du fournisseur : son nom réduit (lettres sans accents et chiffres), pour
    qu'un même fournisseur garde son compte que son SIREN ait été lu ou non. Un nom trop long
    garde son début et une empreinte du nom entier : deux fournisseurs dont les noms commencent
    pareil ne partagent jamais un compte."""
    prefix = settings.supplier_prefix
    plain = unicodedata.normalize("NFKD", party.name or "").encode("ascii", "ignore").decode()
    key = "".join(ch for ch in plain.upper() if ch.isalnum())
    room = AUXILIARY_LENGTH - len(prefix)
    if len(key) <= room:
        return prefix + key
    digest = hashlib.sha256(key.encode()).hexdigest()[:DIGEST_LENGTH].upper()
    return prefix + key[: room - DIGEST_LENGTH] + digest


def purchase_entries(
    document_id: int, inv: Invoice, settings: ExportSettings, number: int, valid_date: date
) -> list[Entry]:
    """Écriture d'achat : charge (HT) et TVA déductible au débit, fournisseur (TTC) au crédit ;
    sens inverse pour un avoir (montants négatifs). `number`, `valid_date` et `document_id` sont
    portés par le FEC ; ils figurent ici pour que l'écriture soit complète."""
    del document_id, number, valid_date
    if (inv.currency or "EUR") != "EUR":
        raise ExportError(
            f"facture {inv.invoice_number} : devise {inv.currency}, conversion en euros non gérée"
        )
    subtotal, tax, total = _amounts(inv)
    vendor = inv.vendor.name or ""
    label = f"{vendor} {inv.invoice_number or ''}".strip()
    if inv.document_type in ("prepayment", "prepayment_credit"):
        # Facture d'acompte : avance au fournisseur (TTC), la charge et la TVA viennent avec la
        # facture de solde, qui solde ce compte.
        debit, credit = _side(total, debit_when_positive=True)
        entries = [
            Entry(settings.prepayment_account, settings.prepayment_label, debit, credit, label)
        ]
        debit, credit = _side(total, debit_when_positive=False)
        entries.append(_supplier(settings, inv.vendor, label, debit, credit))
        return entries
    if has_foreign_vat(inv):
        # TVA d'un autre pays : non déductible sur la déclaration française, elle fait partie
        # de la charge (elle se récupère, le cas échéant, auprès de ce pays).
        subtotal, tax = subtotal + tax, ZERO
    debit, credit = _side(subtotal, debit_when_positive=True)
    entries = [Entry(settings.expense_account, settings.expense_label, debit, credit, label)]
    if tax != 0:
        for rate, amount in _vat_parts(inv, tax):
            debit, credit = _side(amount, debit_when_positive=True)
            vat_label = f"{settings.vat_label} {_rate_text(rate)}"
            entries.append(Entry(settings.vat_account, vat_label, debit, credit, label))
    disbursements = ((-1 if total < 0 else 1) * (inv.disbursements or ZERO)).quantize(ZERO)
    if disbursements:
        debit, credit = _side(disbursements, debit_when_positive=True)
        entries.append(
            Entry(settings.expense_account, settings.disbursement_label, debit, credit, label)
        )
    gap = total - subtotal - tax - disbursements
    if gap != 0:
        account = settings.rounding_charge_account if gap > 0 else settings.rounding_income_account
        debit, credit = _side(gap, debit_when_positive=True)
        entries.append(Entry(account, settings.rounding_label, debit, credit, label))
    prepaid = (inv.prepaid or ZERO) * (-1 if total < 0 else 1)  # même sens que le TTC
    if abs(prepaid) >= abs(total) and not inv.refers_to:
        # Déjà payée (carte, prélèvement) : la dette reste au 401, le règlement la soldera.
        # Une facture de solde qui renvoie à sa facture d'acompte solde, elle, le 409.
        prepaid = ZERO
    if prepaid:
        debit, credit = _side(prepaid, debit_when_positive=False)
        entries.append(
            Entry(settings.prepayment_account, settings.prepayment_label, debit, credit, label)
        )
    if total - prepaid:
        debit, credit = _side(total - prepaid, debit_when_positive=False)
        entries.append(_supplier(settings, inv.vendor, label, debit, credit))
    return entries


def _supplier(
    settings: ExportSettings, vendor: Party, label: str, debit: Decimal, credit: Decimal
) -> Entry:
    return Entry(
        settings.supplier_account,
        settings.supplier_label,
        debit,
        credit,
        label,
        auxiliary_account(settings, vendor),
        vendor.name or "",
    )


def _cell(value: str, separator: str) -> str:
    """Texte sur une seule ligne, sans le séparateur : un libellé ne crée pas de colonne."""
    for char in (separator, "\t", "\r", "\n", "|"):
        value = value.replace(char, " ")
    return value


def _fec_amount(value: Decimal) -> str:
    return f"{value.quantize(ZERO):f}".replace(".", ",")


def _fec_date(value: date | None) -> str:
    return value.strftime("%Y%m%d") if value else ""


def fec_text(
    invoices: Iterable[tuple[int, Invoice]],
    settings: ExportSettings,
    first_number: int,
    valid_date: date,
) -> str:
    """FEC : une ligne d'en-tête, puis les lignes d'écriture ; une écriture par facture,
    numérotée à partir de `first_number`."""
    sep = settings.separator
    lines = [sep.join(FEC_COLUMNS)]
    for number, (document_id, inv) in enumerate(invoices, start=first_number):
        for entry in purchase_entries(document_id, inv, settings, number, valid_date):
            cells = (
                settings.journal_code,
                settings.journal_label,
                str(number),
                _fec_date(inv.invoice_date),
                entry.account,
                entry.account_label,
                entry.auxiliary,
                entry.auxiliary_label,
                inv.invoice_number or str(document_id),
                _fec_date(inv.invoice_date),
                entry.label,
                _fec_amount(entry.debit),
                _fec_amount(entry.credit),
                "",
                "",
                _fec_date(valid_date),
                "",
                "",
            )
            lines.append(sep.join(_cell(c, sep) for c in cells))
    return "\n".join(lines) + "\n"


def _csv_amount(value: Decimal | None, decimal: str) -> str:
    if value is None:
        return ""
    return f"{value.quantize(ZERO):f}".replace(".", decimal)


def _csv_amounts(inv: Invoice) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """HT, TVA, TTC signés du CSV : ceux de l'écriture (HT hors débours, TTC = dette avec les
    débours écrits après le TTC, TVA étrangère dans la charge) ; ceux de la facture quand
    l'écriture est impossible."""
    if inv.document_type in ("prepayment", "prepayment_credit"):
        # Écriture d'acompte : 409 contre 401, ni charge ni TVA.
        return None, None, _signed(inv, inv.total)
    try:
        subtotal, tax, total = _amounts(inv)
    except ExportError:
        return (
            _signed(inv, _csv_subtotal(inv)),
            _signed(inv, _csv_tax(inv)),
            _signed(inv, inv.total),
        )
    if has_foreign_vat(inv):
        subtotal, tax = subtotal + tax, ZERO
    return subtotal, tax, total


def _csv_values(document_id: int, inv: Invoice, decimal: str) -> dict[str, str]:
    subtotal, tax, total = _csv_amounts(inv)
    return {
        "id": str(document_id),
        "numero": inv.invoice_number or "",
        "date": inv.invoice_date.isoformat() if inv.invoice_date else "",
        "echeance": inv.due_date.isoformat() if inv.due_date else "",
        "fournisseur": inv.vendor.name or "",
        "tva_fournisseur": inv.vendor.vat_id or "",
        "iban": inv.vendor.iban or "",
        "ht": _csv_amount(subtotal, decimal),
        "taux": _csv_amount(inv.tax_rate, decimal),
        "tva": _csv_amount(tax, decimal),
        "ttc": _csv_amount(total, decimal),
        "devise": inv.currency or "",
        "type": _csv_type(inv),
        "facture_origine": inv.refers_to or "",
        "acompte": _csv_amount(_signed(inv, inv.prepaid), decimal),
        "retenue": _csv_amount(_signed(inv, inv.retention), decimal),
        "net_a_payer": _csv_amount(_signed(inv, inv.amount_due), decimal),
        "debours": _csv_amount(_signed(inv, inv.disbursements), decimal),
    }


CSV_TYPES = {
    "invoice": "facture",
    "credit_note": "avoir",
    "prepayment": "acompte",
    "prepayment_credit": "avoir d'acompte",
    "other": "autre",
}


def _csv_tax(inv: Invoice) -> Decimal | None:
    """TVA lue, sinon somme de la ventilation par taux (facture à plusieurs taux sans ligne
    « Total TVA »), comme dans l'écriture."""
    return inv.tax_amount if inv.tax_amount is not None else breakdown_tax(inv)


def _csv_subtotal(inv: Invoice) -> Decimal | None:
    """HT de l'écriture : port ou remise appliqués après le sous-total compris."""
    if inv.subtotal is not None:
        return inv.subtotal + after_subtotal(inv)
    if inv.total is None:
        return None
    tax = _csv_tax(inv)
    return None if tax is None else inv.total - tax - (inv.disbursements or ZERO)


MANUAL_ENTRY = {
    "deposit_deducted_in_lines": "acompte déduit avant TVA",
    "document_type_unconfirmed": "type du titre différent du type lu",
    "deposit_unread": "acompte sur la page non lu",
    "deposit_invoice_probable": "facture d'acompte probable",
    "prepayment_with_deduction": "facture de solde probable lue comme acompte",
    "reverse_charge_unread": "autoliquidation sur la page non lue",
    "reverse_charge_possible": "autoliquidation probable",
    "correction_unread": "facture rectificative sans facture d'origine",
    "credit_note_as_deposit": "avoir déduit lu comme acompte",
}
"""Contrôles dont l'écriture automatique serait fausse même approuvée : le réviseur ne peut
corriger ni le type, ni l'acompte, ni le net à payer ; l'écriture est à saisir à la main."""


def exportable(
    rows: Iterable[tuple[int, Invoice]],
    settings: ExportSettings,
    valid_date: date,
    issue_codes: Mapping[int, set[str]] | None = None,
) -> tuple[list[tuple[int, Invoice]], list[str]]:
    """Factures que l'écriture d'achat accepte, et motifs des autres : le FEC et le CSV écartent
    les mêmes (autoliquidation, devise, pro forma, montants incohérents, écriture à saisir à la
    main d'après les contrôles de la facture, `issue_codes`)."""
    kept: list[tuple[int, Invoice]] = []
    rejected: list[str] = []
    for document_id, inv in rows:
        manual = sorted(
            MANUAL_ENTRY[c]
            for c in (issue_codes or {}).get(document_id, set())
            if c in MANUAL_ENTRY
        )
        if manual:
            rejected.append(
                f"facture {inv.invoice_number} : {', '.join(manual)} ; écriture à saisir à la main"
            )
            continue
        try:
            purchase_entries(document_id, inv, settings, 1, valid_date)
        except ExportError as exc:
            rejected.append(str(exc))
        else:
            kept.append((document_id, inv))
    return kept, rejected


def _csv_type(inv: Invoice) -> str:
    """Un total négatif sans titre lu est un avoir, comme dans l'écriture."""
    if inv.document_type is None and inv.total is not None and inv.total < 0:
        return CSV_TYPES["credit_note"]
    return CSV_TYPES[inv.document_type or "invoice"]


def _signed(inv: Invoice, value: Decimal | None) -> Decimal | None:
    """Un avoir est négatif dans le CSV, comme dans l'écriture : un logiciel qui l'importe ne le
    compte pas comme un achat."""
    return None if value is None else _sign(inv) * value


CSV_COLUMNS = tuple(_csv_values(0, Invoice(), ",").keys())


def _csv_cell(value: str, separator: str) -> str:
    value = value.replace("\r", " ").replace("\n", " ")
    if value.startswith(FORMULA_START) and not PLAIN_NUMBER.fullmatch(value):
        value = "'" + value  # un tableur ne l'évalue pas comme une formule
    if separator in value or '"' in value:
        value = '"' + value.replace('"', '""') + '"'
    return value


def csv_text(
    invoices: Iterable[tuple[int, Invoice]],
    columns: Sequence[str],
    separator: str = ";",
    decimal: str = ",",
) -> str:
    unknown = [c for c in columns if c not in CSV_COLUMNS]
    if unknown:
        raise ExportError(f"colonne inconnue : {', '.join(unknown)} (connues : {CSV_COLUMNS})")
    if separator == decimal:
        raise ExportError("le séparateur de colonnes et la marque décimale doivent différer")
    lines = [separator.join(columns)]
    for document_id, inv in invoices:
        values = _csv_values(document_id, inv, decimal)
        lines.append(separator.join(_csv_cell(values[c], separator) for c in columns))
    return "\n".join(lines) + "\n"
