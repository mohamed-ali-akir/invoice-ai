"""Ancrage : chaque valeur extraite par le LLM est-elle vraiment écrite sur le document ?

Un LLM peut inventer une valeur plausible (un numéro de facture, un total recalculé). On cherche
donc chaque valeur dans les mots lus par l'OCR. Le résultat donne trois signaux par champ :
- `match` : ressemblance entre la valeur et le meilleur passage du document (0 à 1) ;
- `ocr_confidence` : confiance moyenne de l'OCR sur les mots de ce passage ;
- `words` : ces mots, avec leurs boîtes, pour les surligner dans l'interface de révision.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from itertools import product

from rapidfuzz import fuzz

from invoice_ai.domain.document import OcrDocument, OcrWord
from invoice_ai.domain.models import (
    DocumentType,
    Invoice,
    Issue,
    Language,
    LineItem,
    RawInvoice,
    RawLineItem,
)
from invoice_ai.domain.normalize import (
    PRO_FORMA,
    REVERSE_CHARGE_TEXT,
    SYMBOLS,
    WORDS,
    document_type,
    normalize,
    parse_amount,
)
from invoice_ai.domain.rules import gross_line_rates, line_gap

FUZZY_FIELDS = {"vendor.name": 0.9, "document_type": 0.9}
VAT_LINE_FIELD = re.compile(r"vat_breakdown\.\d+\.(base|amount)")
"""Bases et montants de la ventilation de TVA : des montants, ancrés comme les autres."""
"""Seuls les noms tolèrent une petite différence (accent, tiret, casse mal lus)."""
OCR_THRESHOLD = 0.75
"""En dessous, l'OCR doute de sa lecture : un humain doit regarder l'image."""

GROUNDED_FIELDS = (
    "invoice_number",
    "invoice_date",
    "due_date",
    "vendor.name",
    "vendor.vat_id",
    "vendor.iban",
    "subtotal",
    "tax_amount",
    "total",
    "purchase_order",
    "document_type",
    "vendor.siren",
    "vendor.siret",
    "customer.siren",
    "refers_to",
    "discount",
    "charges",
    "prepaid",
    "amount_due",
    "recovery_fee",
    "disbursements",
    "retention",
)
"""Champs dont on contrôle l'ancrage. Les identifiants, dates et montants doivent figurer
exactement (un chiffre de différence = valeur non ancrée) ; les adresses et descriptions, longues
et peu critiques, ne bloquent pas l'approbation."""


@dataclass(frozen=True)
class FieldEvidence:
    field: str
    value: str
    match: float
    ocr_confidence: float
    words: tuple[OcrWord, ...]

    @property
    def confidence(self) -> float:
        """Confiance du champ : il faut à la fois une valeur trouvée et une lecture sûre."""
        return self.match * self.ocr_confidence


EDGE_PUNCTUATION = ".,:;#()[]"


def _key(text: str) -> str:
    """Forme de comparaison : sans espaces, sans casse, sans ponctuation aux extrémités.

    L'OCR et le LLM découpent différemment (`"1 234,56 €"` en 3 mots ou 1) et l'OCR colle parfois
    la ponctuation voisine (`"FAC-00042,"`).
    """
    return re.sub(r"\s+", "", text).casefold().strip(EDGE_PUNCTUATION)


GLUED_LABEL = re.compile(r"^(?:n[°º*]|no(?=[.:#\d])|#|date|r[ée]f|facture|invoice)[.:#°º]*")
"""Étiquette que l'OCR colle parfois à sa valeur : « N°FA-1 », « Date:03/06/2026 »."""


AMOUNT_EDGES = re.compile(r"^[-−]|[€$£]$")
"""Signe moins en tête, symbole collé en queue : « -100,00 € », « 1 200,00€ » recopiés sans."""


def _ratio(target: str, window: str) -> float:
    score = fuzz.ratio(target, window)
    bare = GLUED_LABEL.sub("", window)
    if bare != window and bare:
        score = max(score, fuzz.ratio(target, bare))
    if target[:1].isdigit():
        stripped = AMOUNT_EDGES.sub("", window)
        if stripped != window and stripped:
            score = max(score, fuzz.ratio(target, stripped))
    return score / 100


def locate_all(
    value: str, words: list[OcrWord], spread: int = 0
) -> tuple[float, list[tuple[OcrWord, ...]]]:
    """Fenêtres de mots consécutifs les plus proches de `value` : (ressemblance 0..1, fenêtres).

    La ressemblance porte sur la fenêtre entière (`fuzz.ratio`), jamais sur une sous-chaîne :
    « 234 » ne doit pas être trouvé dans « 1234,56 ». Une valeur peut figurer plusieurs fois
    (total = sous-total sans taxe) : toutes les fenêtres au meilleur score sont renvoyées.
    """
    target = _key(value)
    if not target or not words:
        return 0.0, []
    n_tokens = max(1, len(value.split()))
    best_score: float = 0.0
    best: list[tuple[OcrWord, ...]] = []
    sizes = {max(1, n_tokens - 1), n_tokens, n_tokens + 1, n_tokens + 2, *range(1, spread + 1)}
    for size in sorted(sizes):
        for start in range(0, max(1, len(words) - size + 1)):
            window = tuple(words[start : start + size])
            score = _ratio(target, _key(" ".join(w.text for w in window)))
            if score > best_score:
                best_score, best = score, [window]
            elif score == best_score and score > 0 and window[0] not in {b[0] for b in best}:
                best.append(window)
    return best_score, best


def locate(value: str, words: list[OcrWord]) -> tuple[float, tuple[OcrWord, ...]]:
    score, windows = locate_all(value, words)
    return score, windows[0] if windows else ()


def raw_fields(raw: RawInvoice) -> dict[str, str]:
    values = {
        "invoice_number": raw.invoice_number,
        "invoice_date": raw.invoice_date,
        "due_date": raw.due_date,
        "vendor.name": raw.vendor.name,
        "vendor.vat_id": raw.vendor.vat_id,
        "vendor.iban": raw.vendor.iban,
        "subtotal": raw.subtotal,
        "tax_amount": raw.tax_amount,
        "total": raw.total,
        "purchase_order": raw.purchase_order,
        "document_type": raw.document_type,
        "vendor.siren": raw.vendor.siren,
        "vendor.siret": raw.vendor.siret,
        "customer.siren": raw.customer.siren,
        "refers_to": raw.refers_to,
        "discount": raw.discount,
        "charges": raw.charges,
        "prepaid": raw.prepaid,
        "amount_due": raw.amount_due,
        "recovery_fee": raw.recovery_fee,
        "disbursements": raw.disbursements,
        "retention": raw.retention,
    }
    for i, vat in enumerate(raw.vat_breakdown):
        values[f"vat_breakdown.{i}.base"] = vat.base
        values[f"vat_breakdown.{i}.amount"] = vat.amount
    return {path: value for path, value in values.items() if value and value.strip()}


ID_FIELDS = frozenset(
    {"vendor.iban", "vendor.vat_id", "vendor.siren", "vendor.siret", "customer.siren"}
)
"""Identifiants souvent imprimés en groupes (« FR14 2004 1010 … ») mais lus ou repris d'un
bloc : on les cherche aussi sur des fenêtres de plusieurs mots."""
ID_SPREAD = 9


def ground(raw: RawInvoice, document: OcrDocument) -> dict[str, FieldEvidence]:
    words = document.words
    index = _page_lines(document)
    evidence = {}
    for path, value in raw_fields(raw).items():
        score, windows = locate_all(value, words, ID_SPREAD if path in ID_FIELDS else 0)
        found = _pick(path, windows, index)
        conf = sum(w.confidence for w in found) / len(found) if found else 0.0
        if path.endswith(".siren") and score < 1.0:
            score, found, conf = _siren_inside(value, words, score, found, conf)
        evidence[path] = FieldEvidence(path, value, score, conf, found)
    return evidence


def drop_unwritten_line_adjustments(
    raw: RawInvoice, document: OcrDocument
) -> tuple[RawInvoice, list[Issue]]:
    """Remise ou charge de ligne absente de la rangée de sa ligne : le modèle l'a déduite (souvent
    la TVA de la ligne prise pour une remise, ou le prix unitaire recopié). Elle est retirée avant
    tout calcul ; le contrôle « quantité × prix = montant » tranche ensuite, et une vraie remise
    mal lue part en révision par ce contrôle au lieu d'être inventée. Rangée introuvable (montant
    de ligne absent de la page) : rien n'est retiré, le contrôle de la ligne décide seul."""
    issues: list[Issue] = []
    lines = []
    words = document.words
    # Retirer une remise sur la seule arithmétique de la ligne n'est sûr que si la somme des
    # lignes est ensuite recoupée avec le sous-total : un montant brut recopié à la place du net
    # d'une vraie remise y fait apparaître l'écart (`line_sum_mismatch`).
    sum_checked = bool(raw.subtotal) and all(line.amount for line in raw.line_items)
    for number, line in enumerate(raw.line_items, start=1):
        updates: dict[str, None] = {}
        if not (line.discount or line.charge):
            lines.append(line)
            continue
        for name in ("discount", "charge"):
            value = getattr(line, name)
            if value and _is_zero(value):
                updates[name] = None
        if sum_checked and _gross_matches(line):
            # La ligne tombe juste sans elles : le modèle a pris une autre colonne (le taux de
            # TVA « 20 % », la TVA de la ligne) pour une remise ou une charge.
            for name in ("discount", "charge"):
                if getattr(line, name) and name not in updates:
                    updates[name] = None
                    issues.append(
                        Issue(
                            code="line_adjustment_unused",
                            field=f"line_items.{number - 1}.{name}",
                            severity="info",
                            message=f"ligne {number} : quantité × prix = montant, {name} "
                            f"« {getattr(line, name)} » ignoré",
                        )
                    )
            lines.append(line.model_copy(update=updates) if updates else line)
            continue
        rows = _line_rows(line, words)
        for name in ("discount", "charge"):
            value = getattr(line, name)
            if value and _is_zero(value):
                updates[name] = None
                continue
            if value and rows and not any(_written_in(value, row) for row in rows):
                updates[name] = None
                issues.append(
                    Issue(
                        code="line_adjustment_unwritten",
                        field=f"line_items.{number - 1}.{name}",
                        severity="info",
                        message=f"ligne {number} : {name} « {value} » absent de la page, ignoré",
                    )
                )
        lines.append(line.model_copy(update=updates) if updates else line)
    if all(new is old for new, old in zip(lines, raw.line_items, strict=True)):
        return raw, []
    return raw.model_copy(update={"line_items": lines}), issues


PRINTED_AMOUNT = re.compile(
    r"(?<![\d/.,-])\d{1,3}(?:[ \u00a0\u202f.,']?\d{3})*[.,]\d{2}(?![\d/.,])"
)


def unit_price_from_row(raw: RawInvoice, document: OcrDocument) -> tuple[RawInvoice, list[Issue]]:
    """Quantité et prix unitaire lus qui ne tombent pas juste (le modèle a pris la valeur d'une
    autre ligne, l'a inventée, ou a collé la quantité au prix : « 2 879,13 » lu 1 × 2 879,13)
    alors que la rangée de la ligne imprime son montant et un seul couple quantité q, prix v tel
    que q × v = montant : ce couple est retenu. Une ligne que la règle des lignes accepte n'est
    réécrite que si sa quantité ou son prix n'est pas imprimé sur sa rangée ; une ligne au forfait
    (ni quantité ni prix) ne l'est jamais.

    La rangée d'une ligne n'est jamais devinée : elle doit décrire cette ligne strictement mieux
    que toute autre ligne de la facture, porter le montant lu, rester dans sa page, et les rangées
    retenues doivent suivre l'ordre des lignes. Deux montants permutés mènent chacun à la rangée
    de l'autre ligne : rien n'est réparé, le contrôle de la ligne les envoie en révision.
    Seulement si le sous-total est lu et que toutes les lignes ont un montant (somme recoupée)."""
    if not raw.subtotal or not all(line.amount for line in raw.line_items):
        return raw, []
    rows = [row for page in document.pages for row in page.lines()]
    owned = _owned_rows(raw.line_items, rows)
    rates = _vat_rates(raw)
    language = raw.language
    invoice = normalize(raw).invoice
    gross_rates = gross_line_rates(invoice)
    issues: list[Issue] = []
    lines = []
    for k, (line, read) in enumerate(zip(raw.line_items, invoice.line_items, strict=True)):
        found, contested = None, False
        row = owned[k]
        half_read = (read.quantity is None) != (read.unit_price is None)
        refused = line_gap(invoice, read, gross_rates) is not None
        wrong = half_read or refused
        if not wrong and row is not None:
            wrong = any(
                value and locate_all(value, rows[row])[0] < 1.0
                for value in (line.quantity, line.unit_price)
            )
        if wrong and row is not None and _in_order(owned, k):
            price_first = _price_first(rows[:row])
            found = _printed_quantity_and_price(
                line, rows[row], language, rates, gross_rates, price_first
            )
            if found and not _confirmed(line, found, language, price_first, _is_twin(raw, k)):
                found, contested = None, True
        if found is None:
            printed = row if row is not None else _amount_row(line, rows)
            stray = None
            if printed is not None and not refused:  # refusée, la ligne est déjà signalée
                stray = _stray_value(invoice, line, read, rows[printed], gross_rates)
                stray = stray or ("quantity" if contested else None)
            if stray:
                issues.append(
                    Issue(
                        code="line_value_not_on_row",
                        field=f"line_items.{k}.{stray}",
                        severity="warning",
                        message=f"ligne {k + 1} : « {getattr(line, stray) or 'non lu'} » n'est pas "
                        "sur la rangée de la ligne, qui porte un autre nombre",
                    )
                )
            lines.append(line)
            continue
        quantity, price = found
        lines.append(line.model_copy(update={"quantity": quantity, "unit_price": price}))
        issues.append(
            Issue(
                code="unit_price_from_row",
                field=f"line_items.{k}.unit_price",
                severity="info",
                message=f"ligne {k + 1} : {line.quantity} × {line.unit_price} ne tombe pas "
                f"juste ; {quantity} × {price} imprimés sur la rangée = montant, retenus",
            )
        )
    if not issues:
        return raw, []
    return raw.model_copy(update={"line_items": lines}), issues


PLAIN_NUMBER = re.compile(r"[-−]?(?:\d{1,3}(?:[ '’]\d{3})+|\d+)(?:[.,]\d+)*")
MAX_TRIES = 400
"""Couples essayés au plus pour une ligne : une vraie rangée en demande moins de cinquante."""


def _amount_row(line: RawLineItem, rows: list[list[OcrWord]]) -> int | None:
    """La seule rangée qui porte le montant de la ligne et un mot de sa désignation : assez pour
    y vérifier une valeur (désignation coupée sur deux rangées), pas pour y en prendre une."""
    wanted = _description_words(line.description)
    found = [
        r
        for r, row in enumerate(rows)
        if wanted & {w for word in row for w in _description_words(word.text)}
        and line.amount
        and locate_all(line.amount, row)[0] >= 1.0
    ]
    return found[0] if len(found) == 1 else None


def _stray_value(
    invoice: Invoice,
    line: RawLineItem,
    read: LineItem,
    row: list[OcrWord],
    gross_rates: set[Decimal],
) -> str | None:
    """« quantity » ou « unit_price » quand cette valeur n'est pas sur la rangée de la ligne et
    qu'un autre nombre de la rangée, mis à sa place, explique lui aussi le montant : la page prouve
    une autre lecture. Une valeur absente que rien ne contredit ne dit rien : unité, quantité 1
    sous-entendue, prix imprimé ailleurs, forfait."""
    if read.unit_price is None:
        return None
    texts = [w.text.strip("€$£") for w in row]
    named = locate_all(line.description, row)[1] if line.description else []
    known = {id(w) for found in named for w in found}
    printed: dict[range, Decimal] = {}
    for i in range(len(row)):
        for size in (1, 2, 3):
            window = range(i, i + size)
            if i + size > len(row) or any(id(row[j]) in known for j in window):
                continue
            if not (texts[i] and texts[i + size - 1]):
                continue  # « 140,18 € » et « 140,18 » sont le même endroit
            value = _number(" ".join(texts[i : i + size]), invoice.language)
            if value is not None and not (i + size < len(row) and texts[i + size][:1] == "%"):
                printed[window] = value
    where = {
        name: [window for window, value in printed.items() if value == abs(wanted)]
        for name in ("amount", "discount", "charge", "quantity", "unit_price")
        if (wanted := getattr(read, name)) is not None
    }
    if read.quantity is None:
        # Prix seul, absent de la rangée où le montant est imprimé deux fois : « 121,88 € 121,88 € ».
        ends = {window[-1] for window in where.get("amount", [])}
        return None if where["unit_price"] or len(ends) < 2 else "unit_price"
    gross = read.amount is not None and abs(
        abs(read.quantity * read.unit_price) - abs(read.amount)
    ) > Decimal("0.02")
    if read.quantity != read.unit_price and _swapped(
        line, row, where["quantity"], where["unit_price"], gross
    ):
        return "unit_price"
    if len({w[-1] for w in where.get("unit_price", [])}) == 1 and read.unit_price == read.amount:
        where["unit_price"] = []  # prix 140,18 lu sur le seul montant 140,18

    both = ["quantity", "unit_price"]
    missing = [name for name in both if not where.get(name)]
    used = {j for windows in where.values() for window in windows for j in window}
    others = {value for window, value in printed.items() if value and not used & set(window)}
    if not missing:
        return None
    choices = [*([name] for name in missing), both]
    if len(others) ** len(choices[-1]) > MAX_TRIES:
        return missing[0]  # rangée illisible : un humain regarde
    for names in choices:
        for values in product(others, repeat=len(names)):
            tried = read.model_copy(update=dict(zip(names, values, strict=True)))
            if line_gap(invoice, tried, gross_rates) is None:
                return missing[0]
    return None


def _swapped(
    line: RawLineItem,
    row: list[OcrWord],
    counts: list[range],
    prices: list[range],
    gross: bool,
) -> bool:
    """« 3 h 60,00 € » lu 60,00 × 3 : le prix lu porte l'unité d'une quantité, la quantité lue a la
    devise, les centimes ou la place d'un prix. Un taux × une base en euros (« 1 500,00 € × 0,10 »)
    n'est pas inversé, mais tombe juste hors taxes : `gross` dit que le montant est TTC."""
    starts, ends = _with_currency(row)

    def marked(text: str | None, windows: list[range]) -> bool:
        printed = any(w[0] in starts or w[-1] in ends for w in windows)
        return printed or CURRENCY.search(text or "") is not None

    in_currency = marked(line.quantity, counts)
    if QUANTITY_UNIT.search(line.unit_price or ""):
        cents = re.search(r"[.,]\d\d\b", line.quantity or "") is not None
        return in_currency or cents or any(p[-1] < q[0] for p in prices for q in counts)
    measured = any(
        w[-1] + 1 < len(row) and QUANTITY_UNIT.search(f"1 {row[w[-1] + 1].text}") for w in prices
    )
    return in_currency and (measured or (gross and not marked(line.unit_price, prices)))


def _is_line_vat(price: Decimal, amount: Decimal, gross_rates: set[Decimal]) -> bool:
    """« 6 2,00 20 % 2,40 14,40 » : 2,40 est la TVA de la ligne, et 6 fois cette TVA vaut toujours
    son TTC (11 fois à 10 %). Ce n'est pas un prix."""
    return any(
        rate and abs(abs(price) - abs(amount) * rate / (100 + rate)) <= Decimal("0.02")
        for rate in gross_rates
    )


def _number(text: str, language: Language | None) -> Decimal | None:
    """« 10h », « x2 », « 1 200,00 », « 1'000.00 » → le nombre ; None pour un taux (« 20% ») ou un
    texte qui en porte plusieurs."""
    found = PLAIN_NUMBER.findall(text)
    if len(found) != 1 or "%" in text:
        return None
    value = parse_amount(found[0], language).value
    return None if value is None else abs(value)


QUANTITY_TOKEN = re.compile(r"\d{1,4}(?:[.,]00)?")
DECIMAL_QUANTITY = re.compile(r"\d{1,3}[.,]\d")
"""Nombre à une décimale (« 1,5 h ») : une quantité, jamais un prix (deux décimales)."""
CURRENCY = re.compile(r"[€$£]|\b(?:EUR|USD|GBP|CHF)\b", re.I)


def _with_currency(row: list[OcrWord]) -> tuple[set[int], set[int]]:
    """Mots de la rangée où commence, et où finit, un nombre écrit avec sa devise : « 40€ »,
    « 1 500,00 € », « $ 40 ». Une devise isolée suit son nombre, sauf si le dernier nombre de la
    rangée n'a la sienne que devant lui."""
    marked = {j for j, w in enumerate(row) if CURRENCY.search(w.text)}
    numbers = [
        j
        for j, w in enumerate(row)
        if re.search(r"\d", w.text)
        and "%" not in w.text
        and not (j + 1 < len(row) and row[j + 1].text.startswith("%"))
    ]
    glued = marked & set(numbers)
    alone = marked - glued
    last = numbers[-1] if numbers else 0
    before = last - 2 if re.match(r"\d{3}\b", row[last].text) else last - 1  # « $ 1 875.00 »
    if last + 1 not in alone and alone & {before, last - 1}:
        return glued | {j + 1 for j in alone}, glued
    return glued, glued | {j - 1 for j in alone}


QUANTITY_UNIT = re.compile(
    r"^[^€$£/]*\d\s*(?!(?:eur(?:os?)?|usd|dollars?|gbp|chf|francs?|h\.?t|t\.?t\.?c|net|le|la|l['’]|par|per)\b)"
    r"[^\W\d_]+[²³23]?\.?\s*$",
    re.I,
)
"""« 3 h », « 12 m² », « 3 nuits » : l'unité d'une quantité, pas d'un prix (« 60 € », « 60 HT »)."""
TIME_UNIT = re.compile(r"(?i)(?:h|hrs?|heures?|hours?|j|jours?|days?|min)\.?")
DESCRIPTION_WORD = re.compile(r"[^\W\d_]{3,}")


def _description_words(text: str | None) -> set[str]:
    return {w.casefold() for w in DESCRIPTION_WORD.findall(text or "")}


def _owned_rows(items: list[RawLineItem], rows: list[list[OcrWord]]) -> list[int | None]:
    """Pour chaque ligne, l'unique rangée qui porte son montant et sa désignation entière, et la
    décrit strictement mieux que toute ligne d'une autre désignation ; None sinon.

    Lignes jumelles, de mêmes mots (« Écran 27 pouces » deux fois, « Café 1 kg » et « Café
    500 g ») : le montant les départage. Une jumelle sans rangée à elle : le modèle a pu répéter
    ou permuter une désignation, aucune n'en a."""
    wanted = [_description_words(item.description) for item in items]
    found: list[list[int]] = []
    for k, item in enumerate(items):
        hits: list[int] = []
        for r, row in enumerate(rows):
            present = {w for word in row for w in _description_words(word.text)}
            score = len(wanted[k])
            if not wanted[k] or any(len(w & present) >= score for w in wanted if w != wanted[k]):
                continue
            printed = [value and locate_all(value, row)[0] >= 1.0
                       for value in (item.description, item.amount)]  # fmt: skip
            if all(printed):
                hits.append(r)
        found.append(hits)
    lost = [wanted[k] for k, hits in enumerate(found) if not hits]
    return [
        hits[0] if len(hits) == 1 and wanted[k] not in lost else None
        for k, hits in enumerate(found)
    ]


def _in_order(owned: list[int | None], k: int) -> bool:
    """La rangée de la ligne k vient après celles des lignes d'avant et avant celles d'après."""
    row = owned[k]
    assert row is not None
    return all(
        other is None or (j < k and other < row) or (j > k and other > row)
        for j, other in enumerate(owned)
        if j != k
    )


def _percent(text: str | None) -> Decimal | None:
    """« 20 % », « 2,1% » → 20, 2.1 ; tout autre texte → None."""
    match = re.fullmatch(r"\s*(\d{1,2}(?:[.,]\d{1,2})?)\s*%\s*", text or "")
    return Decimal(match.group(1).replace(",", ".")) if match else None


def _vat_rates(raw: RawInvoice) -> set[Decimal]:
    rates = {_percent(v.rate) for v in raw.vat_breakdown} | {_percent(raw.tax_rate)}
    rates |= {Decimal(v.rate.replace(",", ".")) for v in raw.vat_breakdown
              if v.rate and re.fullmatch(r"\d{1,2}(?:[.,]\d{1,2})?", v.rate)}  # fmt: skip
    return {r for r in rates if r is not None}


QUANTITY_HEADER = re.compile(
    r"\b(?:qt[ée]s?|quantit[ée]s?|qty|quantity|nb|nombre|heures?|hours?|jours?|days?)\b", re.I
)
PRICE_HEADER = re.compile(r"\b(?:p\.?\s?u\b|prix|tarif|unit(?:aire|\s+price)|price)", re.I)


def _price_first(above: list[list[OcrWord]]) -> bool | None:
    """Ordre des colonnes d'après l'en-tête du tableau (« PU HT  Qté »), le plus proche au-dessus
    de la ligne ; None sans en-tête."""
    for row in reversed(above):
        text = " ".join(w.text for w in row)
        quantity, price = QUANTITY_HEADER.search(text), PRICE_HEADER.search(text)
        if quantity and price and not re.search(r"\d", text):
            return price.start() < quantity.start()
    return None


def _printed_quantity_and_price(
    line: RawLineItem,
    row: list[OcrWord],
    language: Language | None,
    rates: set[Decimal],
    gross_rates: set[Decimal],
    price_first: bool | None,
) -> tuple[str, str] | None:
    """(quantité, prix) imprimés dans deux colonnes voisines de la rangée de la ligne, ou None."""

    def num(text: str | None) -> Decimal | None:
        return parse_amount(text, language).value if text else None

    # Une remise ou une charge en montant (vraie ou inventée) : la ligne n'est jamais réécrite.
    # Seule exception : une « remise » en % égale à un taux de TVA de la facture, la colonne Taux
    # recopiée ; elle n'est retirée ensuite que si la ligne tombe juste sans elle.
    for adjustment in (line.discount, line.charge):
        if adjustment and not _is_zero(adjustment) and _percent(adjustment) not in rates:
            return None
    quantity, price, amount = num(line.quantity), num(line.unit_price), num(line.amount)
    if amount is None or line.amount is None or amount == 0:
        # Montant nul : tout entier × 0,00 tombe juste, la quantité serait tirée au hasard.
        return None
    if quantity is not None and price is not None:
        gross = abs(quantity * price)
        share = _percent(line.discount)
        net = gross * (1 - share / 100) if share is not None else gross
        if min(abs(gross - abs(amount)), abs(net - abs(amount))) <= Decimal("0.01"):
            # Déjà juste, avec ou sans sa remise en % : rien à réparer.
            return None
    # Le montant de la ligne est sa dernière occurrence : pour une quantité 1, la première est le
    # prix unitaire.
    window = max(locate_all(line.amount, row)[1], key=lambda found: found[0].bbox.left)
    described = _description_words(line.description)
    first = next((i for i, w in enumerate(row) if _description_words(w.text) & described), len(row))
    # Seuls les mots après le début de la description : le n° de ligne en tête n'est pas une
    # quantité.
    rest = [w.text.rstrip("€$£") for w in row[first:]]
    # Les nombres de la désignation (« carton de 6 ») ne sont ni une quantité ni un prix.
    named = locate_all(line.description, row)[1] if line.description else []
    known = {id(w) for found in (window, *named) for w in found}
    taken = {j for j, w in enumerate(row[first:]) if id(w) in known}
    percent = {j for j in range(len(rest) - 1) if rest[j + 1].startswith("%")}
    percent |= {j for j, text in enumerate(rest) if _percent(text) is not None}
    if any(DECIMAL_QUANTITY.fullmatch(t) for j, t in enumerate(rest) if j not in percent):
        # Quantité décimale imprimée (« 1,5 h ») : un entier de la rangée ne la remplace pas.
        return None
    numbers = {j for j, text in enumerate(rest) if re.search(r"\d", text)} - percent
    # « 40 € », « 40€ », « $ 40 » : un prix rond, pas une quantité.
    starts, ends = _with_currency(row)
    numbers -= {j for j in numbers if first + j in starts | ends}
    candidates: set[tuple[str, str]] = set()
    prices: set[Decimal] = set()
    # Prix : chaque fenêtre de 1 à 3 mots (« 1 221,93 ») ; quantité : un entier seul, hors taux
    # (« 20 % »). Seul un couple unique est retenu.
    # Après le prix, l'entier ne commence pas un autre montant : le « 5 » du TTC « 5 595,41 » ×
    # la TVA de la ligne vaut son HT.
    heads = {
        j
        for j in range(len(rest) - 1)
        if j + 1 not in taken and PRINTED_AMOUNT.fullmatch(f"{rest[j]} {rest[j + 1]}")
    }

    for i in range(len(rest)):
        for size in (1, 2, 3):
            piece = " ".join(rest[i : i + size]).strip()
            if i + size > len(rest) or not PRINTED_AMOUNT.fullmatch(piece):
                continue
            value = num(piece)
            if value is None or taken & set(range(i, i + size)):
                continue
            if i + size < len(rest) and TIME_UNIT.fullmatch(rest[i + size]):
                continue  # « 4,00 h » : une quantité
            prices.add(value)
            # Sans en-tête, une devise désigne le prix ; sinon la quantité est imprimée d'abord :
            # dans « 7,50 60 450,00 », 60 est le prix autant que la quantité.
            priced = first + i in starts or first + i + size - 1 in ends
            for j in numbers - taken - set(range(i, i + size)):
                token = rest[j]
                if (j > i and not priced) if price_first is None else (j > i) != price_first:
                    continue

                if not QUANTITY_TOKEN.fullmatch(token):
                    continue

                if j > i and j in heads:
                    continue
                q = Decimal(token.replace(",", "."))
                if q > 0 and abs(q * value - abs(amount)) <= Decimal("0.01"):
                    candidates.add((token, piece))
    if len({(num(token), num(piece)) for token, piece in candidates}) != 1:
        return None
    # « 8 8,00 € 9,52 € » : la quantité 8 et le prix HT 8,00 donnent le même couple.
    token, piece = max(candidates, key=lambda found: found[0].isdigit())
    # Une autre quantité de la rangée explique le montant avec la TVA : aucune n'est retenue.
    # « 5 Bordeaux carton de 6 125,00 750,00 » : 6 × 125 = 5 × 125 + 20 %.
    cent = Decimal("0.02")
    quantities = {Decimal(w.text) for w in row if w.text.isdecimal()} - {num(token)}
    factors = [1 + rate / 100 for rate in gross_rates]
    if any(
        abs(q * v * factor - abs(amount)) <= cent
        for q, v, factor in product(quantities, prices, factors)
    ):
        return None
    if _is_line_vat(num(piece) or Decimal(0), amount, gross_rates):
        return None
    # « 4,00 50,00 » se lit dans les deux sens : ce couple n'est jamais retenu, mais il écarte
    # l'entier d'une désignation tronquée (« Carte cadeau 50 € ») qui tombe juste par hasard.
    return (token, piece) if token.isdigit() else None


def _is_twin(raw: RawInvoice, k: int) -> bool:
    """Une autre ligne porte la même désignation."""
    words = [_description_words(line.description) for line in raw.line_items]
    return words[k] in words[:k] + words[k + 1 :]


def _confirmed(
    line: RawLineItem,
    found: tuple[str, str],
    language: Language | None,
    price_first: bool | None,
    twin: bool,
) -> bool:
    """Le couple imprimé ne contredit pas la lecture. « 40 2,50 100 » : 40 × 2,50 tombe juste aussi.
    Un couple qui prend pour quantité le prix lu, ou pour prix la quantité lue, les inverse, sauf si
    l'autre valeur est lue comme lui (« 8 8,00 € 9,52 € »)."""
    token, piece = (_number(text, language) for text in found)
    count, unit = _number(line.quantity or "", language), _number(line.unit_price or "", language)
    if token != piece and (unit == token != count or count == piece != unit):
        return False
    # Des lignes de même désignation : la rangée est choisie au seul montant, une valeur lue doit la
    # confirmer, ou les deux, collées dans l'ordre imprimé (« 3 625,97 € »).
    printed = "".join(reversed(found) if price_first else found)
    glued = re.sub(r"\s", "", line.unit_price or "").startswith(re.sub(r"\s", "", printed))
    return not twin or token == count or piece == unit or glued


def tax_total_from_breakdown(
    raw: RawInvoice, document: OcrDocument
) -> tuple[RawInvoice, list[Issue]]:
    """TVA totale lue égale à la TVA d'un seul taux d'une ventilation à plusieurs taux (le modèle
    a pris la première ligne du tableau). Remplacée par la somme des TVA par taux seulement si
    tout recoupe : somme des bases = HT, HT + somme des TVA = TTC, et cette somme est imprimée
    sur la page. Sinon rien ne change et les contrôles de la ventilation tranchent."""
    if len(raw.vat_breakdown) < 2:
        return raw, []
    language = raw.language

    def num(text: str | None) -> Decimal | None:
        return parse_amount(text, language).value if text else None

    amounts = [num(v.amount) for v in raw.vat_breakdown]
    bases = [num(v.base) for v in raw.vat_breakdown]
    read, subtotal, total = num(raw.tax_amount), num(raw.subtotal), num(raw.total)
    if None in amounts or None in bases or read is None or subtotal is None or total is None:
        return raw, []
    tax = sum(a for a in amounts if a is not None)
    if (
        read == tax
        or read not in amounts
        or abs(sum(b for b in bases if b is not None) - subtotal) > Decimal("0.02")
        or abs(subtotal + tax - total) > Decimal("0.02")
    ):
        return raw, []
    printed = next(
        (m.group(0) for m in PRINTED_AMOUNT.finditer(document.text) if num(m.group(0)) == tax),
        None,
    )
    if printed is None:
        return raw, []
    issue = Issue(
        code="tax_total_from_breakdown",
        field="tax_amount",
        severity="info",
        message=f"TVA totale lue {raw.tax_amount} = TVA d'un seul taux ; somme des taux "
        f"{printed} imprimée sur la page et cohérente avec HT et TTC, retenue",
    )
    return raw.model_copy(update={"tax_amount": printed}), [issue]


def _gross_matches(line: RawLineItem) -> bool:
    """Quantité × prix unitaire = montant imprimé, au centime près."""
    quantity = parse_amount(line.quantity).value if line.quantity else None
    price = parse_amount(line.unit_price).value if line.unit_price else None
    amount = parse_amount(line.amount).value if line.amount else None
    if quantity is None or price is None or amount is None:
        return False
    return abs(quantity * price - abs(amount)) <= Decimal("0.01")


def _is_zero(value: str) -> bool:
    """« 0,00 », « 0 % », « - » : le modèle écrit ainsi l'absence de remise."""
    return not re.sub(r"[\s0.,%€$£+\-−]", "", value)


def _written_in(value: str, row: list[OcrWord]) -> bool:
    """Valeur présente dans la rangée, au signe, au symbole et à l'espace du « % » près
    (« -10 % » pour « 10 % », « 10% » pour « 10 % », « 244,39 € » pour « 244,39 »)."""
    bare = re.sub(r"\s*%", " %", value.strip().lstrip("-−+").replace("€", "").strip())
    variants = {value, bare, bare.replace(" %", "%")}
    return any(v and locate_all(v, row)[0] >= 1.0 for v in variants)


def _line_rows(line: RawLineItem, words: list[OcrWord]) -> list[list[OcrWord]]:
    """Rangées de la page qui portent le montant de la ligne, privées des mots de ce montant,
    du prix unitaire et de la quantité : ce qu'il reste peut contenir une remise ou une charge."""
    if not line.amount:
        return []
    score, windows = locate_all(line.amount, words)
    if score < 1.0:
        return []
    position = {id(w): i for i, w in enumerate(words)}
    rows = []
    for window in windows:
        start = end = position[id(window[0])]
        while start > 0 and words[start - 1].line == window[0].line:
            start -= 1
        while end + 1 < len(words) and words[end + 1].line == window[0].line:
            end += 1
        row = [w for w in words[start : end + 1] if w not in window]
        for other in (line.unit_price, line.quantity):
            if other:
                found = locate_all(other, row)
                if found[0] >= 1.0:
                    row = [w for w in row if w not in found[1][0]]
        rows.append(row)
    return rows


def _siren_inside(
    value: str, words: list[OcrWord], score: float, found: tuple[OcrWord, ...], conf: float
) -> tuple[float, tuple[OcrWord, ...], float]:
    """SIREN que la page n'imprime que dans le SIRET (ses 9 premiers chiffres) ou dans le n° de
    TVA français (ses 9 derniers) : ancré sur ce numéro."""
    siren = re.sub(r"\D", "", value)
    if len(siren) != 9:
        return score, found, conf
    shape = re.compile(rf"{siren}\d{{5}}|FR[0-9A-Z]{{2}}{siren}")
    for start in range(len(words)):
        for size in range(1, ID_SPREAD + 1):
            window = tuple(words[start : start + size])
            compact = re.sub(r"[^0-9A-Z]", "", " ".join(w.text for w in window).upper())
            if shape.fullmatch(compact):
                return 1.0, window, sum(w.confidence for w in window) / len(window)
            if len(compact) > 17:
                break
    return score, found, conf


def _pick(
    path: str,
    windows: list[tuple[OcrWord, ...]],
    index: dict[int, tuple[int, list[list[OcrWord]]]],
) -> tuple[OcrWord, ...]:
    """Parmi plusieurs occurrences, préfère celle qui suit l'étiquette du champ."""
    if not windows:
        return ()
    for window in windows:
        if id(window[0]) in index:
            before = _context(window[0], index[id(window[0])][1])
            if nearest_label(before) == path:
                return window
    return windows[0]


SIGNED_FIELDS = ("total", "subtotal", "tax_amount")
MINUS = ("-", "−")


def sign_issues(
    evidence: dict[str, FieldEvidence], document_type: DocumentType | None
) -> list[Issue]:
    """Montant imprimé négatif (« -540,00 ») recopié sans son signe sur une facture : l'écriture
    serait un achat au lieu d'un avoir. Un avoir est déjà passé en sens inverse."""
    if document_type in ("credit_note", "prepayment_credit"):
        return []
    for path in SIGNED_FIELDS:
        ev = evidence.get(path)
        if (
            ev is not None
            and ev.words
            and ev.words[0].text.lstrip().startswith(MINUS)
            and not ev.value.lstrip().startswith(MINUS)
        ):
            return [
                Issue(
                    code="sign_lost",
                    field=path,
                    severity="warning",
                    message=f"« {ev.value} » est imprimé négatif : avoir sous forme de facture "
                    "négative ? le signe est à reporter",
                )
            ]
    return []


def grounding_issues(evidence: dict[str, FieldEvidence]) -> list[Issue]:
    issues = []
    for path, ev in evidence.items():
        if path not in GROUNDED_FIELDS and not VAT_LINE_FIELD.fullmatch(path):
            continue
        if ev.match < FUZZY_FIELDS.get(path, 1.0):
            issues.append(
                Issue(
                    code="not_grounded",
                    field=path,
                    severity="warning",
                    message=f"« {ev.value} » introuvable tel quel dans le document "
                    f"(ressemblance {ev.match:.0%}) : valeur peut-être inventée ou mal lue",
                )
            )
        elif ev.ocr_confidence < OCR_THRESHOLD:
            issues.append(
                Issue(
                    code="low_ocr_confidence",
                    field=path,
                    severity="warning",
                    message=f"lecture OCR incertaine de « {ev.value} » "
                    f"(confiance {ev.ocr_confidence:.0%})",
                )
            )
    return issues


# --- Étiquettes : la valeur est-elle à côté de la bonne étiquette ? -------------------------
#
# Trouver la valeur dans le document ne suffit pas : un LLM peut recopier le n° de bon de
# commande comme n° de facture, ou l'échéance comme date. On regarde donc l'étiquette la plus
# proche avant la valeur, sur la même ligne. Si elle appartient à un autre champ, on signale.

LABELS: tuple[tuple[str, str], ...] = (
    (r"n[°o*º]\s*(de\s+)?facture|facture\s*n[°o*º]|invoice\s*(#|no\b\.?|number|n[°o])"
     r"|num[ée]ro(\s+de\s+facture)?|n[°o*º]\s*:|r[ée]f[ée]rence(\s+(de\s+(la\s+)?)?facture)?",
     "invoice_number"),
    (r"date\s+(de\s+(la\s+)?facture|d['’][ée]mission)|invoice\s+date|\bdate\b"
     r"|\bdu$|en\s+date\s+du|[ée]mise?\s+le", "invoice_date"),
    (r"[ée]ch[ée]ance|due\s+date|\bdue\b|payable\s+(le|by|avant)"
     r"|date\s+(limite\s+)?de\s+(paiement|r[èe]glement)"
     r"|[àa]\s+(payer|r[ée]gler)\s+(avant\s+)?le|date\s+limite|exigibilit[ée]", "due_date"),
    (r"bon\s+de\s+commande|purchase\s+order|\bpo\b(\s*(number|no\b\.?|#))?|\bcommande\b"
     r"|(votre|vos|your)\s+r[ée]f[ée]rences?", "purchase_order"),
    (r"(total|montant)(\s+net)?\s+(h\.?\s*t\b\.?|hors\s+tax\w*)|sub\s*-?\s*total|sous[\s-]total"
     r"|hors\s+t\.?\s*v\.?\s*a\b\.?|excl\w*\.?\s+(of\s+)?(vat|tax)", "subtotal"),
    (r"\bt\.?\s*v\.?\s*a\b\.?|\bvat\b|sales\s+tax|\btax\b", "tax_amount"),
    (r"total\s+t\.?\s*t\.?\s*c\b\.?|total\s+due|amount\s+due|net\s+[àa]\s+payer|\btotal\b"
     r"|montant\s+t\.?\s*t\.?\s*c\b\.?|\bt\.?\s*t\.?\s*c\b\.?|[àa]\s+payer|montant\s+[àa]\s+r[ée]gler"
     r"|t\.?\s*v\.?\s*a\.?\s+(incluse|comprise)|incl\w*\.?\s+(of\s+)?(vat|tax)", "total"),
)  # fmt: skip
LABELLED_FIELDS = frozenset(field for _, field in LABELS)
CUSTOMER_LABEL = re.compile(r"factur[ée]\s+[àa]|bill(ed)?\s+to|\bclient\b|\bcustomer\b", re.I)


TITLE_LINES = 12
"""Le titre d'une facture est dans ses premières lignes, sous un en-tête fournisseur parfois long ;
le type retenu est celui du premier titre rencontré, si bien qu'un « acompte versé » plus bas ne
compte pas."""
OTHER_TITLE = re.compile(
    r"\s*(?:devis|quote|quotation|bon\s+de\s+(?:commande|livraison)|purchase\s+order"
    r"|delivery\s+note|relev[ée]s?|r[ée]capitulatif|relance|rappel\s+de\s+paiement|statement)"
    r"\b(?!\s*:)",
    re.I,
)
"""Ligne qui commence par le titre d'un document qui n'est pas une facture ; « Bon de commande :
PO-77 » est une référence dans l'en-tête d'une facture, pas un titre."""


REFERENCE = re.compile(r"\b(?:notre|votre|suivant|selon|r[ée]f\w*|conform\w*|our|your)\b", re.I)
"""« Suivant notre facture pro forma n° PF-1 » : une référence, pas le titre."""


TITLE_CONTINUATION = re.compile(r"\s*(?:d['’ ]\s*)?(?:acompte|avoir)\b", re.I)


def _title_type(lines: list[str]) -> DocumentType | None:
    """Type annoncé par le titre : la première ligne qui porte un titre de facture, d'avoir,
    d'acompte, de ticket ou de note fait foi, même à droite du nom du fournisseur (« Plomberie
    Martin SARL FACTURE ») ; un slogan « Devis gratuit » ou une référence « Bon de livraison n° … »
    ne compte pas. Sans elle, une ligne de titre pro forma, devis ou bon de commande annonce un
    autre document."""
    for n, line in enumerate(lines):
        if PRO_FORMA.search(line) and not REFERENCE.search(line):
            return "other"
        kind = document_type(line)
        if kind == "invoice" and n + 1 < len(lines) and TITLE_CONTINUATION.match(lines[n + 1]):
            # « FACTURE » en gros, « d'acompte n° 1 » dessous : un seul titre sur deux lignes.
            return document_type(f"{line} {lines[n + 1]}")
        if kind is not None and kind != "other":
            return kind
    return "other" if any(OTHER_TITLE.match(line) for line in lines) else None


def title_issues(kind: DocumentType | None, document: OcrDocument) -> list[Issue]:
    """Le type lu par le modèle est recoupé avec le haut de la première page : un « FACTURE
    D'ACOMPTE » ou un « AVOIR » lu comme simple facture (titre tronqué ou omis) part en révision,
    sinon l'acompte passerait en charge et l'avoir en achat."""
    if kind not in (None, "invoice") or not document.pages:
        return []
    lines = [" ".join(w.text for w in line) for line in document.pages[0].lines()[:TITLE_LINES]]
    found = _title_type(lines)
    if found in (None, "invoice"):
        return []
    return [
        Issue(
            code="document_type_unconfirmed",
            field="document_type",
            severity="warning",
            message=f"le haut de la page annonce un document de type « {found} », "
            f"lu comme « {kind or 'inconnu'} » : à vérifier",
        )
    ]


CORRECTION_TEXT = re.compile(
    r"^\s*factures?\s+rectificati\w*\b[^\n]*$"
    r"|(?:factures?\s+rectificati\w*|annule\s+et\s+remplace|remplace\s+(?:la\s+)?facture"
    r"|rectificati\w*\s+de\s+(?:la\s+)?facture|en\s+remplacement\s+de\s+(?:la\s+)?facture)"
    r"(?![^\n]{0,30}\b(?:devis|papier|bon\b|commande|pro\s*-?\s*forma))"
    r"(?=[^\n]{0,40}?(?:n[°o]\s*\S*\d|(?-i:\b[A-Z]{1,6}[-/]?\d{2,})))",
    re.I | re.M,
)
"""Titre « Facture rectificative », ou renvoi à une facture numérotée (« Annule et remplace
FA-2026-0007 ») ; pas une clause de CGV (« toute demande de facture rectificative… »), ni un
devis ou une facture papier remplacés."""
DEPOSIT_TEXT = re.compile(
    r"acomptes?\s+(?:vers[ée]s?|d[ée]duits?|r[ée]gl[ée]s?|per[çc]us?|factur[ée]s?|re[çc]us?"
    r"|pay[ée]s?|n[°o])|d[ée]duction\s+(?:de\s+l['’])?acompte"
    # « Acompte : 180,00 », « Acompte -180,00 », « Acompte du 15/11 » ; pas « Acompte de 30 % ».
    r"|\bacomptes?\b(?!\s*(?:de\s+)?\d+(?:[,.]\d+)?\s*%)(?![^\n]*[àa]\s+la\s+commande)",
    re.I,
)
"""Sans « déjà réglé » : une facture payée par carte ou acquittée l'écrit aussi."""
NO_DEPOSIT = re.compile(r"\s*:?\s*(?:n[ée]ant|aucun|0[,.]00\b|-\s*$|$)", re.I)
"""« Acomptes versés : néant » ou « : 0,00 € » : pas d'acompte."""
CENTS_AMOUNT = r"(?<![\d,./])(-?\d{1,3}(?:[   .]?\d{3})*,\d{2})(?![\d/])"
AMOUNT_DUE_TEXT = re.compile(
    r"(?:(?:net|reste|solde|total|montant)\s+[àa]\s+(?:payer|r[ée]gler)|^\s*[àa]\s+payer"
    r"|(?:reste|solde|montant)\s+d[ûu]\b)"
    r"(?:(?!indemnit|recouvrement|p[ée]nalit|escompte|frais|minimum|major|int[ée]r[êe]t|taux"
    r"|rappel|relance)[^\n]){0,30}?" + CENTS_AMOUNT,
    re.I,
)
"""« Net à payer 8 400,00 » : un montant dû (avec centimes, donc ni un délai ni une date)
différent du TTC lu trahit un acompte non lu."""


DEPOSIT_AMOUNT = re.compile(
    r"(?:(?!indemnit|recouvrement|p[ée]nalit|escompte|total|net\b|frais|\bt\.?v\.?a\b|\bh\.?t\b"
    r"|\bt\.?t\.?c\b|montant|remise|\bport\b|acquis|rembours)[^\n]){0,40}?" + CENTS_AMOUNT,
    re.I,
)
"""Le montant suit l'acompte de près, sans autre étiquette entre eux : dans « Acompte versé non
remboursable. Indemnité forfaitaire : 40,00 € », 40,00 est l'indemnité."""


BARE_DEPOSIT = re.compile(r"acomptes?", re.I)


def _page_amounts(text: str) -> list[Decimal]:
    found = []
    for match in re.finditer(CENTS_AMOUNT, text):
        value = parse_amount(match.group(1), "fr").value
        if value is not None:
            found.append(abs(value))
    return found


def _near(value: Decimal, amounts: list[Decimal]) -> bool:
    return value > 0 and any(abs(value - a) <= Decimal("0.02") for a in amounts)


def _deposit_mentioned(inv: Invoice, text: str) -> bool:
    """« Acompte versé … 300,00 » : un montant non nul suit sur la ligne ; « les acomptes versés
    restent acquis » (clause des CGV) ou « Acompte versé : néant » n'en ont pas.

    Le mot « acompte » seul (« Acompte : 300,00 ») ne suffit que si le reste dû (TTC − acompte)
    est imprimé et que ni l'un ni l'autre n'est le HT, la TVA ou le TTC : « acompte obligatoire
    au-delà de 1 500,00 € », « prochain acompte mensuel : 150,00 € » ou une colonne voisine
    (« 30 % d'acompte … 500,00 100,00 ») ne tombent pas juste avec les totaux."""
    totals = [abs(v) for v in (inv.subtotal, inv.tax_amount, inv.total) if v is not None]
    amounts = _page_amounts(text)
    for found in DEPOSIT_TEXT.finditer(text):
        amount = DEPOSIT_AMOUNT.match(text, found.end())
        deposit = parse_amount(amount.group(1), "fr").value if amount else None
        if not deposit:
            continue
        if not BARE_DEPOSIT.fullmatch(found.group(0)) or inv.total is None:
            return True
        rest = abs(inv.total) - abs(deposit)
        if not _near(abs(deposit), totals) and not _near(rest, totals) and _near(rest, amounts):
            return True
    return False


ACCOUNT_BALANCE = re.compile(
    r"sur\s+votre\s+compte|encours|toutes\s+factures|relev[ée]|ant[ée]rieur", re.I
)
"""« Solde dû sur votre compte : 1 850,00 » : le solde du compte client, pas cette facture."""


EARLY_PAYMENT = re.compile(r"escompte|paiement\s+anticip[ée]", re.I)


def _amount_due_differs(
    total: Decimal | None,
    text: str,
    disbursements: Decimal | None = None,
    retention: Decimal | None = None,
) -> bool:
    """Un solde nul (facture payée par carte, acquittée) ou un net après escompte n'est pas le
    signe d'un acompte."""
    if total is None:
        return False
    extra, kept = disbursements or Decimal(0), retention or Decimal(0)
    expected = {abs(total), abs(total) + extra, abs(total) - kept, abs(total) + extra - kept}
    previous = ""
    dues: list[Decimal] = []
    for line in text.splitlines():
        if EARLY_PAYMENT.search(line) or EARLY_PAYMENT.search(previous):
            previous = line
            continue
        previous = line
        if ACCOUNT_BALANCE.search(line):
            continue
        for found in AMOUNT_DUE_TEXT.finditer(line):
            value = parse_amount(found.group(1).strip(), "fr").value
            if value:
                dues.append(abs(value))
    differing = [v for v in dues if all(abs(v - e) > Decimal("0.02") for e in expected)]
    # Échéancier : « montant à payer au 15/01 : 300,00 » puis « au 15/02 : 300,00 ».
    instalments = len(dues) > 1 and _near(sum(dues, Decimal(0)), list(expected))
    return bool(differing) and not instalments


TAX_TEXT = re.compile(
    r"\b(?:t\.?v\.?a\.?|vat)\b[^\n%]{0,60}?\d+(?:[.,]\d+)?\s*%"
    r"|\bdont\s+(?:t\.?v\.?a\.?|vat)\b[^\n]{0,20}?"
    + CENTS_AMOUNT
    + r"|^[^\n]*\btaux\b[^\n]*\b(?:tva|vat)\b[^\n]*\n[^\n]*\d\s*%",
    re.I | re.M,
)
"""TVA écrite : « TVA 20 % », « dont TVA : 100,00 », tableau « Taux … TVA » en colonnes."""


DEPOSIT_WORD = re.compile(r"\bacomptes?\b", re.I)
CREDIT_WORD = re.compile(r"\bavoirs?\b", re.I)


def _labelled(text: str, word: re.Pattern[str], value: Decimal) -> bool:
    """Une ligne porte le mot et le montant (au signe près)."""
    for line in text.splitlines():
        if not word.search(line):
            continue
        for found in re.finditer(CENTS_AMOUNT, line):
            amount = parse_amount(found.group(1), "fr").value
            if amount is not None and abs(abs(amount) - abs(value)) <= Decimal("0.02"):
                return True
    return False


def _deduction_labels(inv: Invoice, text: str) -> list[Issue]:
    """Montant déduit lu sous le mauvais nom : un acompte rangé en remise (« Acompte HT -300,00 »
    lu comme remise globale) perd la charge et la TVA de l'acompte ; un avoir rangé en acompte
    crédite un 409 jamais débité."""
    issues = []
    reason_says_deposit = bool(inv.discount_reason and DEPOSIT_WORD.search(inv.discount_reason))
    if inv.discount and not reason_says_deposit and _labelled(text, DEPOSIT_WORD, inv.discount):
        issues.append(
            Issue(
                code="deposit_deducted_in_lines",
                field="discount",
                severity="warning",
                message=f"remise {inv.discount} écrite comme acompte sur la page : l'acompte est "
                "au 409, l'écriture du solde est à faire à la main",
            )
        )
    if (
        inv.prepaid
        and _labelled(text, CREDIT_WORD, inv.prepaid)
        and not _labelled(text, DEPOSIT_WORD, inv.prepaid)
    ):
        issues.append(
            Issue(
                code="credit_note_as_deposit",
                field="prepaid",
                severity="warning",
                message=f"acompte {inv.prepaid} écrit comme avoir sur la page : un avoir déduit "
                "n'est pas un acompte (409)",
            )
        )
    return issues


def correction_mentions(inv: Invoice, document: OcrDocument) -> list[Issue]:
    """« Facture rectificative », « Annule et remplace » sur la page sans facture d'origine lue :
    la charge risque d'être comptée deux fois. Vaut aussi pour la page visible d'un Factur-X."""
    if inv.refers_to or not CORRECTION_TEXT.search(document.text):
        return []
    return [
        Issue(
            code="correction_unread",
            field="refers_to",
            severity="warning",
            message="facture rectificative sur la page, facture d'origine non lue : "
            "la charge risque d'être comptée deux fois",
        )
    ]


def unread_mentions(inv: Invoice, document: OcrDocument) -> list[Issue]:
    """Filets sur le texte de la page pour ce que le modèle peut oublier sans que l'ancrage le
    voie (une valeur absente n'est pas « non ancrée ») : facture rectificative sans la facture
    d'origine, acompte déduit sans acompte ni net à payer lus, TVA écrite sans TVA lue."""
    text = document.text
    issues = correction_mentions(inv, document)
    # Le TTC recopié comme net à payer ne lit pas plus l'acompte qu'un net absent.
    due_unread = inv.amount_due is None or (
        inv.total is not None and abs(inv.amount_due) == abs(inv.total)
    )
    if (
        inv.prepaid is None
        and due_unread
        and inv.document_type in (None, "invoice")
        and (
            _deposit_mentioned(inv, text)
            or _amount_due_differs(inv.total, text, inv.disbursements, inv.retention)
        )
    ):
        issues.append(
            Issue(
                code="deposit_unread",
                field="prepaid",
                severity="warning",
                message="acompte déduit sur la page, ni acompte ni net à payer lus : "
                "la dette fournisseur serait le TTC entier",
            )
        )
    issues += _deduction_labels(inv, text)
    # Un taux seul ne suffit pas : sans montant, la TVA d'un ticket en TTC finirait en charge.
    tax_read = (
        inv.tax_amount is not None
        or inv.tax_rate == 0
        or any(line.amount is not None for line in inv.vat_breakdown)
    )
    if not tax_read and TAX_TEXT.search(text):
        issues.append(
            Issue(
                code="tax_unread",
                field="tax_amount",
                severity="warning",
                message="TVA écrite sur la page, aucune TVA lue : elle serait perdue en charge",
            )
        )
    return issues


def reverse_charge_text_issues(flag: bool | None, document: OcrDocument) -> list[Issue]:
    """Mention d'autoliquidation écrite sur la page mais pas lue par le modèle : sans ce filet,
    la facture passerait sans la TVA due (4452 et 445662)."""
    if flag or not REVERSE_CHARGE_TEXT.search(document.text):
        return []
    return [
        Issue(
            code="reverse_charge_unread",
            field="reverse_charge",
            severity="warning",
            message="mention d'autoliquidation sur le document, absente de la lecture : "
            "TVA due par l'acheteur, à vérifier",
        )
    ]


def nearest_label(text: str) -> str | None:
    """Champ de l'étiquette qui finit le plus tard dans `text` (la plus longue en cas d'égalité)."""
    best: tuple[int, int, str] | None = None
    for pattern, field in LABELS:
        for match in re.finditer(pattern, text, re.I):
            key = (match.end(), match.end() - match.start(), field)
            if best is None or key[:2] > best[:2]:
                best = key
    return best[2] if best else None


def _page_lines(document: OcrDocument) -> dict[int, tuple[int, list[list[OcrWord]]]]:
    """id(mot) → (n° de page, lignes de la page)."""
    index: dict[int, tuple[int, list[list[OcrWord]]]] = {}
    for page in document.pages:
        lines = page.lines()
        for word in page.words:
            index[id(word)] = (page.number, lines)
    return index


def _context(first: OcrWord, lines: list[list[OcrWord]]) -> str:
    """Texte avant `first` sur sa ligne."""
    for line in lines:
        if any(w is first for w in line):
            return " ".join(w.text for w in line if w.bbox.left < first.bbox.left)
    return ""


CUSTOMER_WORD = re.compile(r"^(?:factur[ée]e?|bill(?:ed)?|client|customer)\b", re.I)


def _customer_label_above(words: tuple[OcrWord, ...], lines: list[list[OcrWord]]) -> bool:
    """Étiquette client (« Client », « Facturé à ») sur la ligne du dessus, dans la même colonne
    que le nom : en-tête à deux colonnes, fournisseur à gauche, client à droite, ne compte pas."""
    first = words[0]
    left = min(w.bbox.left for w in words)
    right = max(w.bbox.left + w.bbox.width for w in words)
    for i, line in enumerate(lines):
        if any(w is first for w in line):
            return i > 0 and any(
                CUSTOMER_WORD.match(w.text)
                and w.bbox.left < right
                and w.bbox.left + w.bbox.width > left - COLUMN_SLACK
                for w in lines[i - 1]
            )
    return False


COLUMN_SLACK = 40
"""Écart horizontal (pixels) toléré entre une étiquette et la valeur qu'elle coiffe."""


def label_issues(evidence: dict[str, FieldEvidence], document: OcrDocument) -> list[Issue]:
    index = _page_lines(document)
    issues = []
    for path, ev in evidence.items():
        if not ev.words or id(ev.words[0]) not in index:
            continue
        _, lines = index[id(ev.words[0])]
        before = _context(ev.words[0], lines)
        if path in LABELLED_FIELDS:
            label = nearest_label(before)
            # Facture sans TVA (franchise, art. 293 B) : seul un « Total HT », qui est le total.
            vat_free = path == "total" and label == "subtotal" and "tax_amount" not in evidence
            if label is not None and label != path and not vat_free:
                issues.append(
                    Issue(
                        code="label_mismatch",
                        field=path,
                        severity="warning",
                        message=f"« {ev.value} » est écrit à côté de l'étiquette de {label}, "
                        f"pas de {path} : champs peut-être intervertis",
                    )
                )
        if path == "vendor.name" and (
            CUSTOMER_LABEL.search(before) or _customer_label_above(ev.words, lines)
        ):
            issues.append(
                Issue(
                    code="vendor_in_customer_block",
                    field=path,
                    severity="warning",
                    message=f"« {ev.value} » se trouve dans le bloc client : fournisseur et client "
                    "peut-être intervertis",
                )
            )
    return issues


def _any_currency(text: str) -> bool:
    return any(symbol in text for symbol, _ in SYMBOLS) or bool(
        re.search(r"\b(?:EUR|USD|GBP|CHF|CAD|JPY|CNY|AUD)\b", text)
    )


def currency_issues(currency: str | None, document: OcrDocument) -> list[Issue]:
    """La devise retenue doit apparaître sur le document (code ou symbole)."""
    if currency is None:
        return []
    text = document.text
    if currency == "EUR" and not _any_currency(text):
        return []  # facture française sans symbole : l'euro est déduit du fournisseur
    if re.search(rf"\b{re.escape(currency)}\b", text, re.I):
        return []
    if any(symbol in text for symbol, code in SYMBOLS if code == currency):
        return []
    if any(
        re.search(rf"\b{word}\b", text, re.I) for word, code in WORDS.items() if code == currency
    ):
        return []
    return [
        Issue(
            code="currency_not_grounded",
            field="currency",
            severity="warning",
            message=f"ni « {currency} » ni son symbole n'apparaissent sur le document",
        )
    ]
