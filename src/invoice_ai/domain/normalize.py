"""Normalisation déterministe : chaînes brutes recopiées par le LLM → types forts.

Principe : ne jamais deviner en silence. Quand une chaîne admet deux lectures (`03/04/2026`,
`1,234`), on renvoie la lecture la plus probable **et** un problème `ambiguous_*` qui envoie la
facture en révision.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

from invoice_ai.domain.models import (
    DocumentType,
    Invoice,
    Issue,
    Language,
    LineItem,
    OperationCategory,
    Party,
    RawInvoice,
    RawParty,
    VatLine,
)

# --- Devises -------------------------------------------------------------------------------

ISO_CURRENCIES = frozenset(
    [
        "EUR",
        "USD",
        "GBP",
        "CHF",
        "CAD",
        "AUD",
        "JPY",
        "CNY",
        "SEK",
        "NOK",
        "DKK",
        "PLN",
        "CZK",
        "HUF",
        "RON",
        "BGN",
        "MAD",
        "TND",
        "DZD",
        "XOF",
        "XAF",
        "INR",
        "BRL",
        "MXN",
        "ZAR",
        "SGD",
        "HKD",
        "NZD",
        "TRY",
        "AED",
        "SAR",
    ]
)
# Symboles composés d'abord : « CA$ » ne doit pas être lu « $ ».
SYMBOLS: tuple[tuple[str, str], ...] = (
    ("US$", "USD"),
    ("CA$", "CAD"),
    ("AU$", "AUD"),
    ("NZ$", "NZD"),
    ("HK$", "HKD"),
    ("C$", "CAD"),
    ("A$", "AUD"),
    ("S$", "SGD"),
    ("€", "EUR"),
    ("£", "GBP"),
    ("$", "USD"),
    ("¥", "JPY"),
)
SHARED_SYMBOLS = {"$": "USD, CAD, AUD…", "¥": "JPY ou CNY"}
"""Symboles seuls qui désignent plusieurs devises : la lecture retenue est signalée."""
WORDS = {"euro": "EUR", "euros": "EUR", "dollar": "USD", "dollars": "USD", "pound": "GBP"}


@dataclass(frozen=True)
class Currency:
    code: str | None
    shared_symbol: str | None = None
    """Renseigné quand la devise vient d'un symbole partagé (`$`, `¥`)."""


def parse_currency(text: str | None) -> Currency:
    """`"€"` → EUR, `"eur"` → EUR, `"CA$"` → CAD. Code inconnu : renvoyé en majuscules."""
    if text is None or not text.strip():
        return Currency(None)
    cleaned = text.strip()
    for symbol, code in SYMBOLS:
        if cleaned == symbol:
            return Currency(code, symbol if symbol in SHARED_SYMBOLS else None)
    if cleaned.lower() in WORDS:
        return Currency(WORDS[cleaned.lower()])
    code = re.sub(r"[^A-Za-z]", "", cleaned).upper()
    return Currency(code or None)


def currency_from_amount(text: str | None) -> Currency:
    """Devise déduite d'un montant écrit (`"£1,076.98"`, `"1234.56 EUR"`, `"CA$12.00"`)."""
    if not text:
        return Currency(None)
    match = re.search(r"\b([A-Z]{3})\b", text)
    if match and match.group(1) in ISO_CURRENCIES:
        return Currency(match.group(1))
    for symbol, code in SYMBOLS:
        if symbol in text:
            return Currency(code, symbol if symbol in SHARED_SYMBOLS else None)
    return Currency(None)


# --- Montants ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Parsed[T]:
    value: T | None
    ambiguous: bool = False
    error: str | None = None


TYPOGRAPHY = str.maketrans(
    {
        "\u2212": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u00a0": " ",
        "\u202f": " ",
        "\u2009": " ",
        "\u2007": " ",
        "\u2019": "'",
    }
)
"""Signes moins Unicode → `-` ; espaces insécables et fines → espace ; apostrophe typographique →
`'`."""
TAX_WORDS = frozenset({"TTC", "HT", "HTVA", "TVAC"})
CURRENCY_NAMES = re.compile(r"\b(?:euros?|dollars?|pounds?)\b", re.I)
"""« 40 euros » : la devise écrite en toutes lettres après le montant."""
WORD = re.compile(r"\b[A-Za-z]{2,4}\b")
THOUSANDS_ONLY = " '"


DOTTED_TAX = re.compile(r"(?<![\w.])(?:h\.\s?t|t\.\s?t\.\s?c|h\.\s?t\.\s?v\.\s?a)\.?(?!\w)", re.I)
"""« H.T. », « T.T.C. » : les mentions écrites avec des points."""


def _strip_decorations(text: str) -> str:
    """Retire symboles et codes de devise, et les mentions TTC/HT. Rien d'autre."""
    for symbol, _ in SYMBOLS:
        text = text.replace(symbol, " ")
    text = CURRENCY_NAMES.sub(" ", text)
    text = DOTTED_TAX.sub(" ", text)
    return WORD.sub(
        lambda m: " " if m[0].upper() in ISO_CURRENCIES | TAX_WORDS else m[0], text
    ).strip()


def _valid_groups(integer: str, separators: str) -> bool:
    """`1 234 567` / `1.234.567` : premier groupe de 1 à 3 chiffres, puis groupes de 3."""
    parts = re.split(f"[{re.escape(separators)}]", integer) if separators else [integer]
    if len(parts) == 1:
        return parts[0].isdigit()
    return (
        1 <= len(parts[0]) <= 3
        and parts[0].isdigit()
        and all(len(p) == 3 and p.isdigit() for p in parts[1:])
    )


def parse_amount(text: str | None, language: Language | None = None) -> Parsed[Decimal]:
    """Montant écrit → `Decimal`. Grammaire stricte : tout ce qui n'est pas un montant est une erreur.

    Accepté : `"1 234,56 €"`, `"1.234,56"`, `"1,234.56"`, `"£1,076.98"`, `"1234.56 EUR"`,
    `"(12.00)"`, `"−12,00"` (moins Unicode), `"1'234.50"`.
    Refusé (erreur, jamais une valeur inventée) : texte autour (`"Net 30: 1,200.00"`), plusieurs
    nombres (`"2 x 10,00"`), lettres dans les chiffres (`"1O0,00"`, confusion OCR O/0).

    Un séparateur unique suivi de exactement trois chiffres (`"1,234"`, `"1.234"`) peut être un
    séparateur de milliers ou décimal. Lecture selon la langue, et ambiguïté signalée sauf quand
    la convention de la langue est sans équivoque (virgule de milliers en anglais, point de
    milliers en français). `"0,125"` : un groupe de milliers ne commence pas par 0, donc décimal.
    """
    if text is None or not text.strip():
        return Parsed(None)
    body = _strip_decorations(text.translate(TYPOGRAPHY))
    negative = False
    if body.startswith("(") and body.endswith(")"):
        negative, body = True, body[1:-1].strip()
    if body.startswith("-"):
        negative, body = True, body[1:].strip()
    elif body.endswith("-"):  # « 1 500,00- » : moins final de certains logiciels pour les avoirs
        negative, body = True, body[:-1].strip()
    if not body or not re.fullmatch(r"\d[\d .,']*", body) or body[-1] in " .,'":
        return Parsed(None, error=f"montant illisible « {text} »")

    marks = [c for c in body if c in ".,"]
    ambiguous = False
    decimal_sep = ""
    if len(set(marks)) == 2:
        decimal_sep = marks[-1]
        if marks.count(decimal_sep) > 1:
            return Parsed(None, error=f"montant illisible « {text} »")
    elif marks:
        sep = marks[0]
        integer, _, last = body.rpartition(sep)
        if len(marks) == 1 and len(last) != 3:
            decimal_sep = sep
        elif len(marks) == 1:
            leading_zero = integer.replace(" ", "").replace("'", "") == "0"
            conventional_thousands = (language == "en" and sep == ",") or (
                language in COMMA_DECIMAL and sep == "."
            )
            decimal_reading = leading_zero or (language in COMMA_DECIMAL and sep == ",")
            decimal_reading = decimal_reading or (language == "en" and sep == ".")
            decimal_sep = sep if decimal_reading else ""
            ambiguous = not leading_zero and not conventional_thousands

    if decimal_sep:
        integer, _, fraction = body.rpartition(decimal_sep)
    else:
        integer, fraction = body, ""
    other_mark = {".": ",", ",": "."}.get(decimal_sep, ".,")
    thousands = THOUSANDS_ONLY + other_mark
    if not _valid_groups(integer, thousands) or (fraction and not fraction.isdigit()):
        return Parsed(None, error=f"montant illisible « {text} »")
    digits = re.sub(r"\D", "", integer) + (f".{fraction}" if fraction else "")
    try:
        value = Decimal(digits)
    except InvalidOperation:
        return Parsed(None, error=f"montant illisible « {text} »")
    return Parsed(-value if negative else value, ambiguous=ambiguous)


EXEMPT = re.compile(r"exempt|exon[ée]r|n/?a\b|non applicable|autoliquidation|reverse charge", re.I)


def parse_rate(text: str | None, language: Language | None = None) -> Parsed[Decimal]:
    """`"20 %"`, `"VAT 20%"`, `"5,5"` → `Decimal`. Un taux n'a jamais de séparateur de milliers."""
    if text is None or not text.strip():
        return Parsed(None)
    if EXEMPT.search(text):
        return Parsed(Decimal(0))
    match = re.search(r"\d+(?:[.,]\d+)?(?=\s*%)", text) or re.search(r"\d+(?:[.,]\d+)?", text)
    if not match:
        return Parsed(None, error=f"taux illisible « {text} »")
    return Parsed(Decimal(match.group(0).replace(",", ".")))


# --- Dates ---------------------------------------------------------------------------------

MONTHS = {
    # anglais
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4,
    "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9, "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
    # français
    "janvier": 1, "janv": 1, "février": 2, "fevrier": 2, "févr": 2, "fevr": 2, "mars": 3,
    "avril": 4, "avr": 4, "mai": 5, "juin": 6, "juillet": 7, "juil": 7, "août": 8, "aout": 8,
    "septembre": 9, "octobre": 10, "novembre": 11, "décembre": 12, "decembre": 12, "déc": 12,
    # allemand
    "januar": 1, "jänner": 1, "februar": 2, "märz": 3, "maerz": 3, "mär": 3, "juni": 6,
    "juli": 7, "oktober": 10, "okt": 10, "dezember": 12, "dez": 12,
    # espagnol
    "enero": 1, "ene": 1, "febrero": 2, "marzo": 3, "abril": 4, "abr": 4, "mayo": 5,
    "junio": 6, "julio": 7, "agosto": 8, "ago": 8, "septiembre": 9, "setiembre": 9,
    "octubre": 10, "noviembre": 11, "diciembre": 12, "dic": 12,
    # italien
    "gennaio": 1, "gen": 1, "febbraio": 2, "aprile": 4, "maggio": 5, "mag": 5, "giugno": 6,
    "giu": 6, "luglio": 7, "lug": 7, "settembre": 9, "set": 9, "ottobre": 10, "ott": 10,
    "dicembre": 12,
    # néerlandais
    "januari": 1, "februari": 2, "maart": 3, "mrt": 3, "mei": 5, "augustus": 8,
    # « december », « oktober » : déjà en anglais et en allemand
}  # fmt: skip
COMMA_DECIMAL = frozenset({"fr", "de", "es", "it", "nl"})
"""Langues à virgule décimale et point de milliers : `1.234,56`, et `04/03/2026` est le 4 mars."""

ISO_DATE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
NUMERIC_DATE = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$")
MONTH_FIRST = re.compile(r"^([a-zéûèä]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$")
DAY_FIRST = re.compile(
    r"^(\d{1,2})(?:er|st|nd|rd|th|°|º|\.)?(?:\s+de)?(?:\s+|\s*-\s*)([a-zéûèä]+)\.?,?"
    r"(?:\s+de)?(?:\s+|\s*-\s*)(\d{4}|\d{2})$"
)
"""« 4 mars 2026 », « 4. März 2026 », « 4 de marzo de 2026 », « 1° dicembre 2026 »."""


def _year(text: str) -> int:
    year = int(text)
    return year + 2000 if year < 100 else year


def _make(year: int, month: int, day: int, raw: str) -> Parsed[date]:
    try:
        return Parsed(date(year, month, day))
    except ValueError:
        return Parsed(None, error=f"date impossible « {raw} »")


def parse_date(
    text: str | None, language: Language | None = None, currency: str | None = None
) -> Parsed[date]:
    """Date écrite → `date`.

    Formats : ISO, numérique (`04/03/2026`, `4.3.26`), en toutes lettres (FR et EN).
    Une date numérique dont jour et mois sont tous deux ≤ 12 (et différents) est ambiguë :
    - document français : toujours JJ/MM, pas d'ambiguïté ;
    - document anglais : lecture probable selon la devise (USD → MM/JJ, sinon JJ/MM),
      **et** signalée ambiguë, car un fournisseur britannique peut facturer en dollars.
    """
    if text is None or not text.strip():
        return Parsed(None)
    raw = text.strip()
    lowered = re.sub(r"\s+", " ", raw.lower())

    if match := ISO_DATE.match(lowered):
        return _make(int(match[1]), int(match[2]), int(match[3]), raw)

    if match := NUMERIC_DATE.match(lowered):
        first, second, year = int(match[1]), int(match[2]), _year(match[3])
        if first > 12:
            return _make(year, second, first, raw)
        if second > 12:
            return _make(year, first, second, raw)
        if language in COMMA_DECIMAL or first == second or "." in match[0]:  # 02.12 : jour.mois
            return _make(year, second, first, raw)
        month_first = currency == "USD"
        parsed = _make(year, first, second, raw) if month_first else _make(year, second, first, raw)
        return Parsed(parsed.value, ambiguous=True, error=parsed.error)

    if match := MONTH_FIRST.match(lowered):
        month = MONTHS.get(match[1])
        if month:
            return _make(int(match[3]), month, int(match[2]), raw)
    if match := DAY_FIRST.match(lowered):
        month = MONTHS.get(match[2])
        if month:
            return _make(_year(match[3]), month, int(match[1]), raw)
    return Parsed(None, error=f"date illisible « {raw} »")


# --- Identifiants --------------------------------------------------------------------------


ID_LABEL = re.compile(
    r"^\s*(?:(?:identifiant|n[°o]\s*d['’]\s*identification|num[ée]ro|num\.?)\s+)?"
    r"(?:(?:[àa]\s+la|de\s+la|de)\s+)?"
    r"(?:n[°o]\s*(?:de\s+)?)?(?:tva|vat|iban)(?:\s*intra\w*\.?)?"
    r"(?:\s*(?:no\b\.?|n°|number|#))?\s*[:：]?\s*",
    re.I,
)


def compact_id(text: str | None) -> str | None:
    """Numéro de TVA, IBAN : sans l'étiquette recopiée (`"VAT No GB…"`), majuscules, sans espaces
    ni ponctuation."""
    if text is None:
        return None
    value = re.sub(r"[^A-Za-z0-9]", "", ID_LABEL.sub("", text)).upper()
    return value or None


def clean_text(text: str | None) -> str | None:
    if text is None:
        return None
    value = re.sub(r"\s+", " ", text).strip(" :#")
    return value or None


# --- Facture complète ----------------------------------------------------------------------


PAYMENT_TERMS = re.compile(
    r"r[ée]ception|comptant|imm[ée]diat|fin\s+de\s+mois|\bjours?\b|\bdays?\b|receipt"
    r"|livraison|delivery|\bnet\s+\d+\b",
    re.I,
)
"""Échéance écrite en conditions (« à réception », « 30 jours fin de mois ») : pas une date."""


def _due_date(
    issues: list[Issue], text: str | None, when: Callable[[str, str | None], date | None]
) -> date | None:
    if text and PAYMENT_TERMS.search(text) and not re.search(r"\d{1,4}[/.-]\d{1,2}", text):
        issues.append(
            Issue(
                code="due_date_terms",
                field="due_date",
                severity="info",
                message=f"échéance écrite en conditions (« {clean_text(text)} ») : pas de date",
            )
        )
        return None
    return when("due_date", text)


@dataclass
class Normalized:
    invoice: Invoice
    issues: list[Issue] = field(default_factory=list)


def normalize(raw: RawInvoice) -> Normalized:
    """`RawInvoice` → `Invoice`, avec un `Issue` par valeur illisible ou ambiguë."""
    issues: list[Issue] = []
    language = raw.language
    currency_read = parse_currency(raw.currency)
    if currency_read.code is None:
        currency_read = currency_from_amount(raw.total)
    currency = currency_read.code
    vendor = raw.vendor
    if currency is None and (
        vendor.siren or vendor.siret or (vendor.vat_id or "").strip().upper().startswith("FR")
    ):
        currency = "EUR"
        issues.append(
            Issue(
                code="currency_assumed",
                field="currency",
                severity="info",
                message="aucune devise écrite : euro retenu (fournisseur français)",
            )
        )
    if currency_read.shared_symbol:
        symbol = currency_read.shared_symbol
        issues.append(
            Issue(
                code="shared_currency_symbol",
                field="currency",
                # « $ » seul : USD dans l'immense majorité des cas, simple remarque.
                # « ¥ » seul : JPY ou CNY à parts comparables, révision.
                severity="info" if symbol == "$" else "warning",
                message=f"symbole « {symbol} » seul ({SHARED_SYMBOLS[symbol]}) : lu {currency}",
            )
        )

    def amount(path: str, text: str | None) -> Decimal | None:
        if text and path in WORD_AMOUNT_FIELDS and NIL_AMOUNT.fullmatch(text):
            issues.append(
                Issue(
                    code="amount_as_word",
                    field=path,
                    severity="info",
                    message=f"« {text} » : pas de montant",
                )
            )
            # « TVA non applicable », « Exonérée » : pas de TVA ; « Néant » : rien de lu.
            return Decimal(0) if path == "tax_amount" else None
        parsed = parse_amount(text, language)
        _report(issues, path, parsed, text, "amount")
        return parsed.value

    def when(path: str, text: str | None) -> date | None:
        parsed = parse_date(text, language, currency)
        _report(issues, path, parsed, text, "date")
        return parsed.value

    rate = parse_rate(raw.tax_rate, language)
    _report(issues, "tax_rate", rate, raw.tax_rate, "rate")

    lines = []
    for i, item in enumerate(raw.line_items):
        quantity = amount(f"line_items.{i}.quantity", _quantity(item.quantity))
        unit_price = amount(f"line_items.{i}.unit_price", _without_unit(item.unit_price))
        line = LineItem(
            description=clean_text(item.description),
            quantity=quantity,
            unit_price=unit_price,
            discount=_line_discount(issues, i, item.discount, quantity, unit_price, language),
            charge=_magnitude(amount(f"line_items.{i}.charge", item.charge)),
            amount=amount(f"line_items.{i}.amount", item.amount),
        )
        lines.append(line)
        if (
            quantity is not None
            and unit_price is not None
            and line.amount is not None
            and abs(
                quantity * unit_price
                - (line.discount or Decimal(0))
                + (line.charge or Decimal(0))
                - abs(line.amount)
            )
            <= Decimal("0.02")
        ):
            # « 12,500 m² × 32,00 = 400,00 » : le montant de la ligne lève l'ambiguïté.
            confirmed = {f"line_items.{i}.quantity", f"line_items.{i}.unit_price"}
            issues[:] = [
                issue
                for issue in issues
                if not (issue.code == "ambiguous_amount" and issue.field in confirmed)
            ]
    invoice = Invoice(
        language=language,
        invoice_number=clean_text(raw.invoice_number),
        invoice_date=when("invoice_date", raw.invoice_date),
        due_date=_due_date(issues, raw.due_date, when),
        currency=currency,
        vendor=_party(raw.vendor),
        customer=_party(raw.customer),
        subtotal=amount("subtotal", raw.subtotal),
        tax_rate=rate.value,
        tax_amount=amount("tax_amount", raw.tax_amount),
        total=amount("total", raw.total),
        purchase_order=clean_text(raw.purchase_order),
        line_items=lines,
        document_type=_document_type(issues, raw.document_type),
        refers_to=clean_text(raw.refers_to),
        vat_breakdown=[
            VatLine(
                base=amount(f"vat_breakdown.{i}.base", vat.base),
                rate=_rate(issues, f"vat_breakdown.{i}.rate", vat.rate, language),
                amount=amount(f"vat_breakdown.{i}.amount", vat.amount),
            )
            for i, vat in enumerate(raw.vat_breakdown)
        ],
        discount=(
            _percent_discount(issues, raw.discount, lines, language)
            if raw.discount and "%" in raw.discount
            else _magnitude(amount("discount", raw.discount))
        ),
        charges=_magnitude(amount("charges", raw.charges)),
        discount_reason=clean_text(raw.discount_reason),
        prepaid=_magnitude(amount("prepaid", raw.prepaid)),
        disbursements=_magnitude(amount("disbursements", raw.disbursements)),
        retention=_magnitude(amount("retention", raw.retention)),
        amount_due=amount("amount_due", raw.amount_due),
        late_penalty=clean_text(raw.late_penalty),
        early_payment_discount=clean_text(raw.early_payment_discount),
        recovery_fee=_recovery_fee(issues, raw.recovery_fee, language),
        delivery_address=clean_text(raw.delivery_address),
        operation_category=operation_category(raw.operation_category),
        vat_on_debits=vat_on_debits(raw.vat_on_debits),
        reverse_charge=reverse_charge(raw.reverse_charge, raw.tax_rate),
    )
    return Normalized(invoice, issues)


def _rate(
    issues: list[Issue], path: str, text: str | None, language: Language | None
) -> Decimal | None:
    parsed = parse_rate(text, language)
    _report(issues, path, parsed, text, "rate")
    return parsed.value


TITLE_GLUE = r"(?:\s*n[°o]\s*[\w-]+)?\s*[-/:|–—]?\s*"
"""Ce qui peut séparer « Facture » de « Avoir » ou « Acompte » dans un même titre (« FACTURE
AVOIR », « Facture n° 12 - Acompte ») : le match est alors plus long que « Facture » seul et
l'emporte. « Facture de solde (acompte déduit) » reste une facture."""

NOT_DEDUCTED = r"(?!\s*(?:vers[ée]|d[ée]dui|r[ée]gl))"
"""« Facture n° 12 - Acompte déduit » : une facture de solde, pas une facture d'acompte."""
PRO_FORMA = re.compile(r"pro\s*-?\s*forma", re.I)
"""« Facture pro forma » n'est pas une facture, où que la mention se trouve dans le titre."""
DOCUMENT_TITLES: tuple[tuple[re.Pattern[str], DocumentType], ...] = (
    (
        re.compile(
            r"avoirs?\s+(?:d['’ ]?\s*|sur\s+(?:facture\s+d['’ ]?\s*)?)acompte"
            r"|credit\s+note\s+(?:on|for)\s+(?:a\s+)?(?:deposit|down\s*payment)",
            re.I,
        ),
        "prepayment_credit",
    ),
    (
        re.compile(
            r"\bdevis\b|\bquote\b|quotation|bon\s+de\s+commande|purchase\s+order"
            r"|bon\s+de\s+livraison(?!\s*(?:/|-|–|et|valant)\s*factur)|delivery\s+note"
            r"|relev[ée]s?\s+(?:mensuel\s+)?de\s+factur\w*|r[ée]capitulatif|\brelance\b"
            r"|rappel\s+de\s+paiement|statement\s+of\s+account",
            re.I,
        ),
        "other",
    ),
    (
        re.compile(
            rf"facture\s+d['’ ]?\s*avoir|factur\w*{TITLE_GLUE}avoirs?\b"
            r"|^\s*avoirs?\b|\bavoirs?\s*(?:$|n[°o]|num[ée]ro|\d)"
            r"|credit\s*(?:note|memo)|note\s+de\s+cr[ée]dit",
            re.I | re.M,
        ),
        "credit_note",
    ),
    (
        re.compile(
            rf"facture\s+d['’ ]?\s*acompte|factur\w*{TITLE_GLUE}acomptes?\b{NOT_DEDUCTED}"
            r"|\bacomptes?\b(?!\s*(?:de\s+)?\d+(?:[,.]\d+)?\s*%|[^\n]*?[àa]\s+la\s+commande)"
            + NOT_DEDUCTED
            + r"|\bdeposit\b|down\s*payment"
            r"|advance\s+payment|prepayment",
            re.I,
        ),
        "prepayment",
    ),
    (
        re.compile(
            r"bon\s+de\s+livraison\s*(?:/|-|–|et|valant)\s*factur\w*"
            r"|factur\w*|invoice|\bbill\b|note\s+d['’ ]honoraires|\bticket\b|\bre[çc]us?\b"
            r"|\breceipt\b|\bnote\b|\baddition\b|situation\s+(?:de\s+travaux|n[°o])",
            re.I,
        ),
        "invoice",
    ),
)


def document_type(text: str | None) -> DocumentType | None:
    """Titre du document → type, d'après le mot de tête : « Facture rectificative annulant l'avoir
    AV-12 » est une facture, « Avoir sur facture FA-12 » un avoir, « Facture d'acompte » un
    acompte. Un titre inconnu donne None (traité comme une facture, sans deviner)."""
    if not text:
        return None
    if PRO_FORMA.search(text):
        return "other"
    found = [
        (match.start(), -(match.end() - match.start()), kind)
        for pattern, kind in DOCUMENT_TITLES
        if (match := pattern.search(text))
    ]
    return min(found)[2] if found else None


GOODS = re.compile(r"\bbiens?\b|livraisons?\s+de\s+biens|marchandises?|\bgoods\b", re.I)
SERVICES = re.compile(r"prestations?|\bservices?\b(?!\s+apr[èe]s)", re.I)
BOTH = re.compile(r"mixte|\bdouble\b|\bmixed\b|\bboth\b", re.I)
NEGATED = re.compile(
    r"\b(?:hors|sans|sauf|except[ée]?|excluding|pas\s+de|non)\s+\w+(?:\s+de\s+\w+)?", re.I
)
"""« hors prestation de services », « sans livraison de biens » : le terme nié ne compte pas."""


def operation_category(text: str | None) -> OperationCategory | None:
    if not text:
        return None
    text = NEGATED.sub(" ", text)
    goods, services = bool(GOODS.search(text)), bool(SERVICES.search(text))
    if BOTH.search(text) or (goods and services):
        return "mixed"
    if goods:
        return "goods"
    if services:
        return "services"
    return None


DEBITS = re.compile(r"d[ée]bits?\b", re.I)
TAX_MENTION = re.compile(r"\btva\b|\btaxe\b|\bvat\b|\btax\b", re.I)
NEGATED_DEBITS = re.compile(
    r"\b(?:pas|non|sans|no|not)\b\W+(?:[\w']+\W+){0,8}?d[ée]bits?\b"
    r"|d[ée]bits?\s*:\s*(?:non|no)\b",
    re.I,
)
"""La négation porte sur les débits seulement si elle les précède de près : « … d'après les
débits - escompte non pratiqué » reste une option exercée."""


def vat_on_debits(text: str | None) -> bool | None:
    """Mention « Option pour le paiement de la TVA d'après les débits » : True ; absente : None.
    Une mention de débit sans TVA (« Débit le 05/07 par prélèvement ») n'est pas l'option."""
    if not text or not DEBITS.search(text) or not TAX_MENTION.search(text):
        return None
    return not NEGATED_DEBITS.search(text)


REVERSE_CHARGE_TEXT = re.compile(
    r"auto[-\s]?liquidation|reverse[-\s]+charge|\bart(?:icle|\.)?\s*283\b"
    r"|\barticle\s+196\b|\b262\s*ter[,\s]+(?:I\b|du\s+CGI|CGI)"
    r"|\bart(?:icle|\.)?\s*138\b(?=[^\n]{0,40}(?:directive|2006/112|\bCE\b|\bUE\b|\bCGI\b))"
    r"|livraisons?\s+intra[-\s]?communautaires?|intra[-\s]?community\s+(?:supply|delivery)"
    r"|innergemeinschaftlich\w*|steuerschuldnerschaft|due\s+par\s+le\s+preneur",
    re.I,
)
"""Mention d'autoliquidation cherchée dans le texte entier : sans « intracommunautaire » seul,
qui figure sur toute facture française (« N° TVA intracommunautaire »), ni « 283-2 » sans
« article », qu'un code postal (28320) ou un montant (2832,00) contient."""
REVERSE_CHARGE = re.compile(
    r"auto[-\s]?liquidation|reverse[-\s]+charge|\b283[-\s]?2|art(?:icle|\.)?\s*283\b"
    r"|article\s+196\b|intra[-\s]?communautaire|intra[-\s]?community|\b262\s*ter\b"
    r"|art(?:icle|\.)?\s*138\b|innergemeinschaftlich\w*|steuerschuldnerschaft"
    r"|due\s+par\s+le\s+preneur",
    re.I,
)


def reverse_charge(*texts: str | None) -> bool | None:
    """Mention d'autoliquidation (dans sa propre zone ou à la place du taux) : True ; sinon None."""
    return True if any(t and REVERSE_CHARGE.search(t) for t in texts) else None


def _document_type(issues: list[Issue], text: str | None) -> DocumentType | None:
    kind = document_type(text)
    if kind is None and text and text.strip():
        issues.append(
            Issue(
                code="unknown_document_type",
                field="document_type",
                severity="warning",
                message=f"titre « {clean_text(text)} » : type de document inconnu, à préciser",
            )
        )
    return kind


def _line_discount(
    issues: list[Issue],
    i: int,
    text: str | None,
    quantity: Decimal | None,
    unit_price: Decimal | None,
    language: Language | None,
) -> Decimal | None:
    """Remise de ligne en montant ; « 10 % » est ramené en montant sur quantité × prix."""
    if not text or not text.strip():
        return None
    path = f"line_items.{i}.discount"
    if "%" in text:
        rate = _rate(issues, path, text, language)
        if rate is None or quantity is None or unit_price is None:
            return None
        return (quantity * unit_price * abs(rate) / 100).quantize(Decimal("0.01"))
    parsed = parse_amount(text, language)
    _report(issues, path, parsed, text, "amount")
    return _magnitude(parsed.value)


NUMBER_WITH_UNIT = re.compile(
    r"^\s*([-+]?\d[\d\s  .,]*?)\s*(?:€|eur(?:os?)?\b)?\s*(?:ht\b|ttc\b)?\s*"
    r"(?:/\s*[^\d\s]+|[^\d\s]+)?\s*$",
    re.I,
)


FLAT_QUANTITY = re.compile(r"\s*(?:forfaits?|forf\.?|ft\.?|ens\.?|ensemble|lot|u\.?|-+|–)\s*", re.I)


def _quantity(text: str | None) -> str | None:
    """Quantité écrite « Forfait », « Ft », « Ens. », « Lot » ou « - » : pas de quantité, la ligne
    reste recoupée par son montant."""
    if text and FLAT_QUANTITY.fullmatch(text):
        return None
    return _without_unit(text)


def _without_unit(text: str | None) -> str | None:
    """« 3 h », « 2 jours », « 450,00 €/jour » : l'unité écrite après une quantité ou un prix
    unitaire n'est pas un montant illisible."""
    if not text or not re.search(r"[^\W\d_]", text):
        return text
    found = NUMBER_WITH_UNIT.match(text)
    return found.group(1).strip() if found else text


FEE_IN_EUROS = re.compile(r"(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur(?:os?)?\b)", re.I)


def _recovery_fee(
    issues: list[Issue], text: str | None, language: Language | None
) -> Decimal | None:
    """Indemnité forfaitaire : une mention, souvent recopiée avec son texte (« 40 € (art. D.
    441-5) », « quarante euros »). Illisible, c'est une remarque, pas une erreur de montant."""
    if not text or not text.strip():
        return None
    parsed = parse_amount(text, language)
    if parsed.value is not None:
        _report(issues, "recovery_fee", parsed, text, "amount")
        return parsed.value
    if found := FEE_IN_EUROS.search(text):
        return Decimal(found.group(1).replace(",", "."))
    if re.search(r"\bquarante\b", text, re.I):
        return Decimal(40)
    issues.append(
        Issue(
            code="unreadable_mention",
            field="recovery_fee",
            severity="info",
            message=f"indemnité forfaitaire « {clean_text(text)} » : montant non lu",
        )
    )
    return None


PERCENT = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")


def _percent_discount(
    issues: list[Issue], text: str, lines: list[LineItem], language: Language | None
) -> Decimal | None:
    """Remise globale écrite en pourcentage (« Remise 5 % ») : ramenée en montant sur la somme
    des lignes. Sans lignes complètes, elle reste inconnue et la somme des lignes n'est pas
    recoupée contre elle."""
    found = PERCENT.search(text)
    rate = _rate(issues, "discount", found.group(0) if found else text, language)
    amounts = [line.amount for line in lines]
    if rate is None or not amounts or any(a is None for a in amounts):
        return None
    base = sum((a for a in amounts if a is not None), Decimal(0))
    return (abs(base) * abs(rate) / 100).quantize(Decimal("0.01"))


def _magnitude(value: Decimal | None) -> Decimal | None:
    """Remise, frais et acomptes sont des grandeurs : « Remise -33,33 » imprimé avec son signe
    se lit 33,33. Le sens (facture ou avoir) vient du total."""
    return None if value is None else abs(value)


def _digits(text: str | None) -> str | None:
    if text is None:
        return None
    digits = re.sub(r"\D", "", text)
    return digits or None


def _party(raw: RawParty) -> Party:
    return Party(
        name=clean_text(raw.name),
        address=clean_text(raw.address),
        vat_id=compact_id(raw.vat_id),
        iban=compact_id(raw.iban),
        siren=_digits(raw.siren),
        siret=_digits(raw.siret),
        rcs=clean_text(raw.rcs),
    )


WORD_AMOUNT_FIELDS = frozenset(
    {"tax_amount", "discount", "charges", "prepaid", "retention", "amount_due"}
)
NIL_AMOUNT = re.compile(
    r"\s*(?:tva\s+)?(?:n[ée]ant|offerts?|gratuit\w*|exon[ée]r\w*|non\s+applicable|sans\s+objet"
    r"|n/a)\b.*",
    re.I | re.S,
)
"""Mention écrite à la place d'un montant de pied (Sage, EBP, micro-entrepreneur)."""


def _report[T](
    issues: list[Issue], path: str, parsed: Parsed[T], text: str | None, kind: str
) -> None:
    if parsed.error:
        issues.append(
            Issue(code=f"unparseable_{kind}", field=path, severity="error", message=parsed.error)
        )
    elif parsed.ambiguous:
        message = (
            f"« {text} » : jour/mois ambigu, lecture retenue {parsed.value}"
            if kind == "date"
            else f"« {text} » : séparateur ambigu (milliers ou décimales), lu {parsed.value}"
        )
        issues.append(
            Issue(code=f"ambiguous_{kind}", field=path, severity="warning", message=message)
        )
