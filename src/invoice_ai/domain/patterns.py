"""Champs très structurés (IBAN, n° de TVA) : un motif sur le texte est plus fiable qu'un LLM.

Mesuré sur le banc (reports/eval-1-qwen2.5-7b.md) : qwen2.5:7b oubliait l'IBAN dans 45 % des
factures, car il est en pied de page, loin du bloc fournisseur. Quand le LLM ne renvoie rien mais
que le document porte un IBAN ou un n° de TVA étiqueté, on le reprend du texte, et on le signale.
Les sommes de contrôle de `rules.py` s'appliquent ensuite comme pour une valeur extraite.
"""

from __future__ import annotations

import re

from stdnum import iban as std_iban

from invoice_ai.domain.models import Issue, RawInvoice

# Les valeurs ne traversent jamais une fin de ligne ([ \t], pas \s) : la ligne suivante (« BIC … »,
# « SIRET … ») n'est pas une suite de l'identifiant.
IBAN = re.compile(r"\bIBAN\b[ \t]*[:：]?[ \t]*([A-Z]{2}[ \t]?\d{2}(?:[ \t]?[A-Z0-9]){10,30})", re.I)
VAT = re.compile(
    r"\b(?:N[°o][ \t]*(?:de[ \t]+)?)?(?:TVA|VAT|USt)"
    r"(?:[ \t-]*(?:intracom\w*|Id[ \t-]?Nr|ID|Reg(?:istration)?)\b)?\.?[ \t]*"
    r"(?:No\b\.?|N[°o]|number|#)?[ \t]*[:：]?[ \t]*"
    r"([A-Z]{2,3}[ \t.-]?[0-9][0-9A-Z \t.-]{6,16}[0-9A-Z])",
    re.I,
)
MIN_IBAN = 15


VAT_SHAPE = re.compile(
    r"(?:AT|BE|BG|CY|CZ|DE|DK|EE|EL|ES|FI|FR|GB|HR|HU|IE|IT|LT|LU|LV|MT|NL|PL|PT|RO|SE|SI|SK"
    r"|XI|CH|NO)(?=(?:[A-Z]*\d){6})[0-9A-Z]{8,14}"
)
"""Un n° de TVA commence par un code pays et compte au moins six chiffres : « TVA EUR 1 234.56 »
ou « TVA art 293 B du CGI » n'en sont pas."""


def _first(pattern: re.Pattern[str], text: str) -> str | None:
    for match in pattern.finditer(text):
        value = re.sub(r"[\s.-]", "", match.group(1)).upper()
        if any(ch.isdigit() for ch in value):
            return value
    return None


CUSTOMER_BLOCK = re.compile(
    r"^[ \t]*(?:bill(?:ed)?[ \t]+to|sold[ \t]+to|customer|client|factur[ée]e?[ \t]+[àa]"
    r"|adresse[ \t]+de[ \t]+facturation|destinataire)\b",
    re.I | re.M,
)
CUSTOMER_BLOCK_LINES = 4


def _customer_spans(text: str, vendor_name: str | None) -> list[tuple[int, int]]:
    """Bloc client (« Bill to: », « Facturé à : ») : sa ligne et les suivantes, jusqu'à une ligne
    vide ou au nom du fournisseur ; un n° de TVA lu là est celui du client."""
    spans = []
    name = (vendor_name or "").strip().lower()
    for found in CUSTOMER_BLOCK.finditer(text):
        start = end = found.start()
        for n, line in enumerate(text[start:].split("\n")):
            if n and (not line.strip() or (name and name in line.lower())):
                break
            if n > CUSTOMER_BLOCK_LINES:
                break
            end += len(line) + 1
        spans.append((start, end))
    return spans


def _vat(text: str, exclude: tuple[str, ...], vendor_name: str | None = None) -> str | None:
    """Premier n° de TVA bien formé hors du bloc client ; ceux qui contiennent un identifiant
    exclu (le n° de TVA ou le SIREN du client) sont écartés."""
    spans = _customer_spans(text, vendor_name)
    for match in VAT.finditer(text):
        if any(a <= match.start() < b for a, b in spans):
            continue
        value = re.sub(r"[\s.-]", "", match.group(1)).upper()
        if VAT_SHAPE.fullmatch(value) and not any(x and x in value for x in exclude):
            return value
    return None


def _compact(value: str | None) -> str:
    return re.sub(r"[\s.-]", "", value or "").upper()


DIRECT_DEBIT = re.compile(
    r"pr[ée]l[èe]v|votre\s+compte|d[ée]bit[ée]|your\s+account|vos\s+coordonn[ée]es\s+bancaires"
    r"|mandat\s+sepa|sur\s+le\s+compte",
    re.I,
)
MASKED = re.compile(r"X{4}|\*{3}")
"""IBAN masqué (« FR76 3000 4XXX XXXX … ») : celui du client, jamais une valeur à reprendre."""
"""« Montant prélevé sur votre compte IBAN … » : l'IBAN du client, pas celui du fournisseur."""


def _iban(text: str) -> str | None:
    """Le motif peut avaler un mot collé (« … 606 BIC ») : on garde le plus long préfixe dont la
    clé de contrôle est juste. Sans préfixe valide, la valeur brute part aux règles (IBAN invalide)."""
    value = None
    for match in IBAN.finditer(text):
        context_start = match.start()
        for _ in range(3):  # sa ligne et les deux précédentes
            context_start = text.rfind("\n", 0, max(context_start - 1, 0)) + 1
            if context_start == 0:
                break
        if DIRECT_DEBIT.search(text[context_start : match.start()]):
            continue
        if MASKED.search(text[match.start() : match.end() + 12]):
            continue
        candidate = re.sub(r"[\s.-]", "", match.group(1)).upper()
        if any(ch.isdigit() for ch in candidate):
            value = candidate
            break
    if value is None:
        return None
    for end in range(len(value), MIN_IBAN - 1, -1):
        if std_iban.is_valid(value[:end]):
            return value[:end]
    return value


def fill_missing_ids(raw: RawInvoice, text: str) -> tuple[RawInvoice, list[Issue]]:
    issues = []
    vendor = raw.vendor
    updates: dict[str, str] = {}
    if not vendor.iban and (iban := _iban(text)):
        updates["iban"] = iban
    customer = (_compact(raw.customer.vat_id), _compact(raw.customer.siren))
    if not vendor.vat_id and (vat := _vat(text, customer, vendor.name)):
        updates["vat_id"] = vat
    for name, value in updates.items():
        issues.append(
            Issue(
                code="filled_from_text",
                field=f"vendor.{name}",
                severity="info",
                message=f"{name} absent de l'extraction, repris du texte par motif : {value}",
            )
        )
    if not updates:
        return raw, []
    return raw.model_copy(update={"vendor": vendor.model_copy(update=updates)}), issues
