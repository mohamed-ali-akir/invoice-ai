"""Circuit de validation (GRILLE.md, A5) : entreprise destinataire, seuils d'approbation par
montant, fichiers de fournisseurs et de bons de commande.

Tout est pur : les fichiers arrivent en octets, sont décodés et contrôlés ici, et chaque valeur
fausse (clé de SIREN, de TVA ou d'IBAN, montant non fini ou démesuré, chiffres non ASCII) est
refusée avec sa ligne. Un fichier n'entre jamais à moitié.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from stdnum import vatin
from stdnum.exceptions import ValidationError
from stdnum.fr import siren as fr_siren

from invoice_ai.domain.iban import check_iban

MAX_DIGITS = 12
"""Chiffres avant la virgule d'un montant importé : au-delà, ce n'est pas une commande."""
MAX_ROWS = 20_000
MAX_ERRORS_SHOWN = 10
FRENCH_VAT = re.compile(r"FR[0-9A-Z]{2}(\d{9})")


class ImportRejected(ValueError):
    """Fichier refusé en entier ; `errors` donne chaque ligne fautive."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        shown = errors[:MAX_ERRORS_SHOWN]
        more = len(errors) - len(shown)
        text = " ; ".join(shown) + (f" ; et {more} autre(s) erreur(s)" if more > 0 else "")
        super().__init__(f"fichier refusé, rien n'est importé : {text}")


def _ascii(text: str, label: str) -> str:
    if not text.isascii():
        raise ValueError(f"{label} « {text[:40]} » : caractères non ASCII")
    return text


def compact(text: str | None) -> str:
    """Identifiant sans espaces, points ni tirets, en majuscules."""
    return re.sub(r"[\s.\-]", "", text or "").upper()


def parse_siren(text: str) -> str:
    value = compact(_ascii(text, "SIREN"))
    if not (value.isdigit() and fr_siren.is_valid(value)):
        raise ValueError(f"SIREN « {text[:40]} » : 9 chiffres et clé de Luhn attendus")
    return value


def parse_vat(text: str) -> str:
    value = compact(_ascii(text, "n° de TVA"))
    try:
        vatin.validate(value)
    except ValidationError as exc:
        raise ValueError(f"n° de TVA « {text[:40]} » : clé ou format faux") from exc
    return value


def parse_iban(text: str) -> str:
    value = compact(_ascii(text, "IBAN"))
    try:
        check_iban(value)
    except ValidationError as exc:
        raise ValueError(f"IBAN « {text[:40]} » : clé de contrôle ou format faux") from exc
    return value


AMOUNT = re.compile(r"-?\d+([.,]\d+)?")
AMBIGUOUS = re.compile(r"-?[1-9]\d{0,2}[.,]\d{3}")  # « 0,125 » n'est pas un nombre de milliers
THOUSANDS_DOT = re.compile(r"-?[1-9]\d{0,2}(\.\d{3})+(,\d+)?")
THOUSANDS_COMMA = re.compile(r"-?[1-9]\d{0,2}(,\d{3})+(\.\d+)?")
CURRENCY = re.compile(r"^(€|eur)\s*|\s*(€|eur)$", re.IGNORECASE)


def parse_amount(text: str) -> Decimal:
    """Montant écrit à la française ou à l'anglaise (`1 200,50`, `1.200,50`, `1,200.50`,
    `1.234.567`, `12,00 €`, `12 EUR`), fini, borné. Un seul séparateur suivi d'exactement trois
    chiffres (`1.200`, `1,200`) est refusé comme ambigu (milliers ou décimales ?). Rien
    d'autre : ni exposant, ni `_`, ni signe `+`, ni `-0`, ni autre devise."""
    cleaned = re.sub(r"[\s'’]", "", CURRENCY.sub("", text.strip()))
    _ascii(cleaned, "montant")
    if AMBIGUOUS.fullmatch(cleaned):
        raise ValueError(f"montant « {text[:40]} » : ambigu, écrire 1200,00 ou 1.20")
    if THOUSANDS_DOT.fullmatch(cleaned):
        cleaned = cleaned.replace(".", "")
    elif THOUSANDS_COMMA.fullmatch(cleaned):
        cleaned = cleaned.replace(",", "")
    if not AMOUNT.fullmatch(cleaned):
        raise ValueError(f"montant « {text[:40]} » : nombre attendu (1200,50)")
    value = Decimal(cleaned.replace(",", "."))
    if value.adjusted() >= MAX_DIGITS:
        raise ValueError(f"montant « {text[:40]} » : 12 chiffres au plus avant la virgule")
    if cleaned.startswith("-") and not value:
        raise ValueError(f"montant « {text[:40]} » : zéro négatif")
    return value


def siren_of_vat(vat: str | None) -> str | None:
    match = FRENCH_VAT.fullmatch(compact(vat))
    return match.group(1) if match else None


def sirens(siren: str | None, siret: str | None, vat: str | None) -> frozenset[str]:
    """SIREN d'une partie : écrit, tiré du SIRET ou du n° de TVA français."""
    found = {compact(siren), compact(siret)[:9] if len(compact(siret)) == 14 else ""}
    found.add(siren_of_vat(vat) or "")
    return frozenset(s for s in found if len(s) == 9 and s.isascii() and s.isdigit())


def name_key(text: str | None) -> str | None:
    """Nom comparé sans casse, espaces ni ponctuation."""
    key = "".join(ch for ch in (text or "").casefold() if ch.isalnum())
    return key or None


NOISE_WORDS = frozenset(
    {
        "sa", "sas", "sasu", "sarl", "eurl", "sci", "snc", "scop", "scp", "selarl", "gie",
        "ste", "societe", "ets", "etablissement", "etablissements", "et", "and", "cie",
        "de", "du", "des", "la", "le", "les", "l", "d",
    }
)  # fmt: skip
"""Mots qui ne distinguent pas une entreprise : formes juridiques, « Ets », articles, « et »."""


def name_words(text: str | None) -> frozenset[str]:
    """Mots significatifs d'un nom : sans accents, casse, ponctuation ni mots de `NOISE_WORDS`."""
    spelled = (
        (text or "").replace("œ", "oe").replace("Œ", "OE").replace("æ", "ae").replace("Æ", "AE")
    )
    plain = unicodedata.normalize("NFKD", spelled).encode("ascii", "ignore").decode()
    plain = re.sub(r"(?<=[A-Za-z])\.(?=[A-Za-z])", "", plain)  # « S.A.R.L. » = « SARL »
    words = re.findall(r"[a-z0-9]+", plain.casefold())
    return frozenset(w for w in words if w not in NOISE_WORDS)


def same_vendor_name(a: str | None, b: str | None) -> bool:
    """Identité d'un fournisseur (classement d'un IBAN) : mêmes mots significatifs, ni plus ni
    moins (« Ets Martin » et « Martin SAS », mais pas « Martin » et « Martin Informatique »).
    Un nom sans mot latin ne prouve rien."""
    wa = name_words(a)
    return bool(wa) and wa == name_words(b)


def names_conflict(a: str | None, b: str | None) -> bool:
    """Deux noms d'une même entité (même SIREN, ou client et entreprise paramétrée) qui ne
    peuvent pas la désigner : tolérant, les mots de l'un peuvent n'être qu'une partie de ceux
    de l'autre (enseigne, « Informatique », « France »). Sans mot latin d'un côté, on ne
    conclut pas."""
    wa, wb = name_words(a), name_words(b)
    return bool(wa) and bool(wb) and not (wa <= wb or wb <= wa)


def order_in_reference(order: str, reference: str) -> bool:
    """Le n° de commande figure dans la référence, délimité par un caractère non
    alphanumérique, le début ou la fin (« PO BC-002 » oui, « BC-0025 » non)."""
    chunks = re.findall(r"[0-9a-z]+", order.casefold())
    if not chunks:
        return False
    pattern = r"[^0-9a-z]*".join(re.escape(chunk) for chunk in chunks)
    return re.search(rf"(?<![0-9a-z]){pattern}(?![0-9a-z])", reference.casefold()) is not None


# --- Entreprise destinataire ------------------------------------------------------------------


@dataclass(frozen=True)
class Company:
    """Entreprise cliente à qui les factures doivent être adressées (O8)."""

    siren: str | None = None
    vat_id: str | None = None
    name: str | None = None

    @property
    def sirens(self) -> frozenset[str]:
        return sirens(self.siren, None, self.vat_id)


def parse_company(siren: str | None, vat_id: str | None, name: str | None) -> Company:
    """Réglage de l'entreprise : SIREN ou n° de TVA obligatoire, clés contrôlées, et le SIREN
    contenu dans un n° de TVA français doit être le même."""
    siren_value = parse_siren(siren) if siren and siren.strip() else None
    vat_value = parse_vat(vat_id) if vat_id and vat_id.strip() else None
    if siren_value is None and vat_value is None:
        raise ValueError("SIREN ou n° de TVA de l'entreprise requis")
    derived = siren_of_vat(vat_value)
    if siren_value and derived and derived != siren_value:
        raise ValueError(f"le n° de TVA {vat_value} ne contient pas le SIREN {siren_value}")
    clean_name = (name or "").strip()[:200] or None
    return Company(siren=siren_value or derived, vat_id=vat_value, name=clean_name)


# --- Seuils d'approbation ---------------------------------------------------------------------

ApprovalLevels = tuple[tuple[Decimal, int], ...]
MAX_APPROVERS = 5


def parse_levels(text: str) -> ApprovalLevels:
    """`5000:2,20000:3` : au-delà de 5 000 TTC deux approbateurs distincts, au-delà de 20 000
    trois. Seuils et nombres strictement croissants."""
    levels: list[tuple[Decimal, int]] = []
    for part in text.split(","):
        amount, sep, count = part.partition(":")
        if not sep:
            raise ValueError(f"niveau « {part.strip()[:40]} » : MONTANT:APPROBATEURS attendu")
        threshold = parse_amount(amount)
        count = count.strip()
        if not (count.isascii() and count.isdigit() and 1 <= int(count) <= MAX_APPROVERS):
            raise ValueError(f"niveau « {part.strip()[:40]} » : 1 à {MAX_APPROVERS} approbateurs")
        if threshold <= 0:
            raise ValueError(f"niveau « {part.strip()[:40]} » : seuil positif attendu")
        if levels and (threshold <= levels[-1][0] or int(count) <= levels[-1][1]):
            raise ValueError("seuils et nombres d'approbateurs strictement croissants attendus")
        levels.append((threshold, int(count)))
    return tuple(levels)


def required_approvals(total: Decimal | None, levels: ApprovalLevels) -> int:
    """Approbateurs distincts exigés par le montant TTC (1 sous le premier seuil)."""
    if total is None:
        return 1
    return max([1, *(count for threshold, count in levels if abs(total) > threshold)])


# --- Fichiers importés -------------------------------------------------------------------------


def decode_csv(content: bytes) -> str:
    """UTF-8 (avec ou sans BOM), sinon Windows-1252 (export Excel) ; autre chose est refusé."""
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ImportRejected(["encodage illisible : enregistrer le fichier en UTF-8"])


def _column(text: str) -> str:
    """Nom de colonne sans accents, casse ni ponctuation (`N° TVA` → `ntva`)."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return name_key(plain) or ""


def _rows(
    text: str, required: Iterable[str], known: Iterable[str], one_of: Iterable[str] = ()
) -> list[tuple[int, dict[str, str]]]:
    """Lignes du CSV (séparateur `;`, `,` ou tabulation, lu sur l'en-tête) avec leur numéro."""
    lines = text.splitlines()
    if not lines or not lines[0].strip():
        raise ImportRejected(["fichier vide : une ligne d'en-tête est attendue"])
    delimiter = max(";,\t", key=lines[0].count)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        return _read_rows(reader, required, known, one_of)
    except csv.Error as exc:
        raise ImportRejected([f"ligne {reader.line_num} : CSV illisible ({exc})"]) from exc


def _read_rows(
    reader: Any, required: Iterable[str], known: Iterable[str], one_of: Iterable[str]
) -> list[tuple[int, dict[str, str]]]:
    names = [_column(h) for h in next(reader)]
    missing = [c for c in required if c not in names]
    options = list(one_of)
    if options and not set(options) & set(names):
        missing.append(" ou ".join(options))
    if missing:
        raise ImportRejected([f"colonne(s) absente(s) : {', '.join(missing)}"])
    wanted = set(known)
    rows: list[tuple[int, dict[str, str]]] = []
    errors: list[str] = []
    for cells in reader:
        number = reader.line_num
        if not any(c.strip() for c in cells):
            continue
        if len(cells) != len(names):
            errors.append(f"ligne {number} : {len(cells)} colonne(s) au lieu de {len(names)}")
            continue
        rows.append(
            (number, {n: c.strip() for n, c in zip(names, cells, strict=True) if n in wanted})
        )
        if len(rows) > MAX_ROWS:
            raise ImportRejected([f"plus de {MAX_ROWS} lignes"])
    if errors:
        raise ImportRejected(errors)
    if not rows:
        raise ImportRejected(["aucune ligne après l'en-tête"])
    return rows


@dataclass(frozen=True)
class VendorRow:
    line: int
    name: str | None
    siren: str | None
    vat_id: str | None
    iban: str | None


def parse_vendor_file(content: bytes) -> list[VendorRow]:
    """Colonnes `nom`, `siren`, `tva`, `iban` (en-tête obligatoire ; `nom` facultatif). Chaque
    ligne a un SIREN ou un n° de TVA ; un fournisseur à plusieurs IBAN tient sur plusieurs
    lignes."""
    text = decode_csv(content)
    out: list[VendorRow] = []
    errors: list[str] = []
    rows = _rows(text, ["iban"], ["nom", "siren", "tva", "iban"], one_of=["siren", "tva"])
    for line, row in rows:
        try:
            siren = parse_siren(row["siren"]) if row.get("siren") else None
            vat = parse_vat(row["tva"]) if row.get("tva") else None
            iban = parse_iban(row["iban"]) if row.get("iban") else None
            if siren is None and vat is None:
                raise ValueError("ni SIREN ni n° de TVA")
            derived = siren_of_vat(vat)
            if siren and derived and derived != siren:
                raise ValueError(f"le n° de TVA {vat} ne contient pas le SIREN {siren}")
        except ValueError as exc:
            errors.append(f"ligne {line} : {exc}")
            continue
        name = (row.get("nom") or "").strip()[:200] or None
        out.append(VendorRow(line, name, siren or derived, vat, iban))
    if errors:
        raise ImportRejected(errors)
    return out


@dataclass(frozen=True)
class PurchaseOrder:
    number: str
    amount: Decimal
    """Montant TTC commandé."""


PO_TOLERANCE = Decimal("0.01")
"""Écart relatif toléré entre la facture et la commande (1 %, au moins 2 centimes)."""


def parse_order_file(content: bytes) -> list[PurchaseOrder]:
    """Colonnes `numero` et `montant_ttc`."""
    text = decode_csv(content)
    out: list[PurchaseOrder] = []
    errors: list[str] = []
    for line, row in _rows(text, ["numero", "montantttc"], ["numero", "montantttc"]):
        number = row["numero"][:100]
        try:
            if name_key(number) is None:
                raise ValueError("n° de commande vide")
            amount = parse_amount(row["montantttc"])
        except ValueError as exc:
            errors.append(f"ligne {line} : {exc}")
            continue
        out.append(PurchaseOrder(number, amount))
    if errors:
        raise ImportRejected(errors)
    return out
