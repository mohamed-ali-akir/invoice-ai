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

from rapidfuzz import fuzz

from invoice_ai.domain.document import OcrDocument, OcrWord
from invoice_ai.domain.models import Issue, RawInvoice
from invoice_ai.domain.normalize import SYMBOLS, WORDS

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


def locate_all(value: str, words: list[OcrWord]) -> tuple[float, list[tuple[OcrWord, ...]]]:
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
    for size in sorted({max(1, n_tokens - 1), n_tokens, n_tokens + 1, n_tokens + 2}):
        for start in range(0, max(1, len(words) - size + 1)):
            window = tuple(words[start : start + size])
            score = fuzz.ratio(target, _key(" ".join(w.text for w in window))) / 100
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


def ground(raw: RawInvoice, document: OcrDocument) -> dict[str, FieldEvidence]:
    words = document.words
    index = _page_lines(document)
    evidence = {}
    for path, value in raw_fields(raw).items():
        score, windows = locate_all(value, words)
        found = _pick(path, windows, index)
        conf = sum(w.confidence for w in found) / len(found) if found else 0.0
        evidence[path] = FieldEvidence(path, value, score, conf, found)
    return evidence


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
            before, _ = _context(window[0], index[id(window[0])][1])
            if nearest_label(before) == path:
                return window
    return windows[0]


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
    (r"n[°o*º]\s*(de\s+)?facture|facture\s*n[°o*º]|invoice\s*(#|no\b\.?|number|n[°o])", "invoice_number"),
    (r"date\s+(de\s+(la\s+)?facture|d['’][ée]mission)|invoice\s+date|\bdate\b", "invoice_date"),
    (r"[ée]ch[ée]ance|due\s+date|\bdue\b|payable\s+(le|by|avant)", "due_date"),
    (r"bon\s+de\s+commande|purchase\s+order|\bpo\b(\s*(number|no\b\.?|#))?|\bcommande\b", "purchase_order"),
    (r"total\s+ht|sub\s*-?\s*total|sous[\s-]total", "subtotal"),
    (r"\btva\b|\bvat\b|sales\s+tax|\btax\b", "tax_amount"),
    (r"total\s+ttc|total\s+due|amount\s+due|net\s+[àa]\s+payer|\btotal\b", "total"),
)  # fmt: skip
LABELLED_FIELDS = frozenset(field for _, field in LABELS)
CUSTOMER_LABEL = re.compile(r"factur[ée]\s+[àa]|bill(ed)?\s+to|\bclient\b|\bcustomer\b", re.I)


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


def _context(first: OcrWord, lines: list[list[OcrWord]]) -> tuple[str, list[str]]:
    """Texte avant `first` sur sa ligne, et les deux lignes précédentes."""
    for i, line in enumerate(lines):
        if any(w is first for w in line):
            before = " ".join(w.text for w in line if w.bbox.left < first.bbox.left)
            previous = [" ".join(w.text for w in lines[j]) for j in range(max(0, i - 2), i)]
            return before, previous
    return "", []


def label_issues(evidence: dict[str, FieldEvidence], document: OcrDocument) -> list[Issue]:
    index = _page_lines(document)
    issues = []
    for path, ev in evidence.items():
        if not ev.words or id(ev.words[0]) not in index:
            continue
        _, lines = index[id(ev.words[0])]
        before, previous = _context(ev.words[0], lines)
        if path in LABELLED_FIELDS:
            label = nearest_label(before)
            if label is not None and label != path:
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
            CUSTOMER_LABEL.search(before) or any(CUSTOMER_LABEL.search(p) for p in previous[-1:])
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


def currency_issues(currency: str | None, document: OcrDocument) -> list[Issue]:
    """La devise retenue doit apparaître sur le document (code ou symbole)."""
    if currency is None:
        return []
    text = document.text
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
