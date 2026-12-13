"""Factures électroniques structurées : Factur-X (XML CII embarqué dans un PDF/A-3), CII et UBL
seuls.

Le XML fait foi : ses valeurs sont lues telles quelles, sans OCR ni LLM. Le fichier vient de
l'extérieur, donc il est traité comme hostile :
- taille plafonnée avant toute lecture ;
- UTF-8 exigé, toute déclaration `<!DOCTYPE` ou `<!ENTITY` refusée (entité externe, « billion
  laughs ») ; le parseur lxml n'ouvre ni DTD, ni réseau, ni entités, ni arbre géant ;
- validation contre le schéma XSD du format (Factur-X de MINIMUM à EXTENDED, UBL 2.1), fourni par
  la bibliothèque `factur-x`, qui ne reçoit jamais d'octets bruts, seulement l'arbre déjà parsé.
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from facturx import parse_ubl_cii_xml, xml_check_xsd
from lxml import etree
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, DictionaryObject, StreamObject

from invoice_ai.domain.models import (
    Invoice,
    LineItem,
    Party,
    RawInvoice,
    RawLineItem,
    RawParty,
    RawVatLine,
    VatLine,
)
from invoice_ai.domain.structured import DOCUMENT_TYPES

XML_MAX_BYTES = 2 * 1024 * 1024
"""Une facture EN 16931 de mille lignes tient dans moins de 2 Mo."""

ATTACHMENT_NAMES = ("factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml")
DECLARATION = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.I)


class EInvoiceError(ValueError):
    """Fichier refusé : XML hostile, mal formé ou hors schéma. Le message ne cite aucune valeur."""


@dataclass(frozen=True)
class EInvoice:
    raw: RawInvoice
    invoice: Invoice
    flavor: str
    """`factur-x` (CII) ou `ubl`."""
    level: str
    """Profil : `minimum`, `basicwl`, `basic`, `en16931`, `extended`."""
    type_code: str | None
    """BT-3 : 380 facture, 381 avoir, 386 acompte…"""


def _parser() -> etree.XMLParser:
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
        remove_comments=True,
        remove_pis=True,
    )


def parse_xml(data: bytes) -> etree._Element:
    if len(data) > XML_MAX_BYTES:
        raise EInvoiceError(f"XML trop gros : {len(data)} octets (plafond {XML_MAX_BYTES})")
    if b"\x00" in data:
        # UTF-16 ou UTF-32 : un texte ASCII y est aussi de l'UTF-8 valide, et le filtre DOCTYPE
        # sur les octets ne le verrait pas.
        raise EInvoiceError("XML refusé : encodage autre que UTF-8")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EInvoiceError("XML refusé : encodage autre que UTF-8") from exc
    if DECLARATION.search(data):
        raise EInvoiceError("XML refusé : déclaration DOCTYPE ou ENTITY interdite")
    try:
        root = etree.fromstring(data, parser=_parser())
    except etree.XMLSyntaxError as exc:
        raise EInvoiceError(f"XML mal formé (ligne {exc.lineno})") from exc
    if root is None:
        raise EInvoiceError("XML vide")
    return root


def embedded_xml(path: Path) -> bytes | None:
    """XML Factur-X (ou ZUGFeRD, XRechnung) joint au PDF, s'il y en a un.

    La pièce jointe n'est décompressée que jusqu'au plafond : un flux FlateDecode de quelques
    centaines de Ko peut se décompresser en dizaines de Go (bombe de décompression)."""
    try:
        reader = PdfReader(str(path))
        names = _dict(reader.trailer["/Root"]).get("/Names")
        tree = _dict(names).get("/EmbeddedFiles") if names is not None else None
        if tree is None:
            return None
        for name, filespec in _name_tree(_dict(tree), depth=0):
            if name.lower() in ATTACHMENT_NAMES:
                stream = _dict(_dict(filespec["/EF"])["/F"])
                if not isinstance(stream, StreamObject):
                    return None
                return _bounded(stream)
    except EInvoiceError:
        raise
    except (PyPdfError, KeyError, TypeError, AttributeError, ValueError, RecursionError):
        return (
            None  # PDF illisible ou arbre des pièces jointes faussé : le chargeur ordinaire tranche
        )
    return None


MAX_ATTACHMENTS = 64


def _dict(obj: object) -> DictionaryObject:
    """Objet PDF résolu, qui doit être un dictionnaire (sinon le PDF est faussé)."""
    resolved = obj.get_object() if hasattr(obj, "get_object") else obj
    if not isinstance(resolved, DictionaryObject):
        raise TypeError("objet PDF inattendu")
    return resolved


def _name_tree(node: DictionaryObject, depth: int) -> list[tuple[str, DictionaryObject]]:
    """Paires (nom, filespec) de l'arbre des noms, profondeur et nombre bornés."""
    if depth > 8:
        return []
    found: list[tuple[str, DictionaryObject]] = []
    names = node.get("/Names")
    if isinstance(names, ArrayObject):
        for index in range(0, min(len(names), 2 * MAX_ATTACHMENTS) - 1, 2):
            found.append((str(names[index]), _dict(names[index + 1])))
    kids = node.get("/Kids")
    if isinstance(kids, ArrayObject):
        for kid in kids[:MAX_ATTACHMENTS]:
            found += _name_tree(_dict(kid), depth + 1)
    return found[:MAX_ATTACHMENTS]


def _bounded(stream: StreamObject) -> bytes:
    raw: bytes = stream._data  # octets tels que stockés, sans décodage par pypdf
    filters = stream.get("/Filter")
    chain = [str(f) for f in filters] if isinstance(filters, ArrayObject) else [str(filters or "")]
    chain = [f for f in chain if f]
    if not chain:
        data = raw
    elif chain == ["/FlateDecode"] and stream.get("/DecodeParms") is None:
        inflater = zlib.decompressobj()
        try:
            data = inflater.decompress(raw, XML_MAX_BYTES + 1)
        except zlib.error as exc:
            raise EInvoiceError("pièce jointe XML corrompue") from exc
        if inflater.unconsumed_tail:
            data += b"x"  # il reste à décompresser : au-delà du plafond
    else:
        raise EInvoiceError(f"pièce jointe XML : filtre non pris en charge ({', '.join(chain)})")
    if len(data) > XML_MAX_BYTES:
        raise EInvoiceError(f"XML trop gros : plus de {XML_MAX_BYTES} octets une fois décompressé")
    return data


def read_xml_file(path: Path) -> bytes:
    size = path.stat().st_size
    if size > XML_MAX_BYTES:
        raise EInvoiceError(f"XML trop gros : {size} octets (plafond {XML_MAX_BYTES})")
    return path.read_bytes()


def read_einvoice(data: bytes) -> EInvoice:
    root = parse_xml(data)
    try:
        xml_check_xsd(root)
    except Exception as exc:  # la bibliothèque lève Exception pour toute non-conformité
        raise EInvoiceError(f"XML non conforme à son schéma : {_first_line(exc)}") from exc
    try:
        bt = parse_ubl_cii_xml(root, date_as="string", float_as="string", check_xsd=False)
    except Exception as exc:
        raise EInvoiceError(f"XML illisible : {type(exc).__name__}") from exc
    flavor = "ubl" if "oasis" in (etree.QName(root).namespace or "") else "factur-x"
    raw = _raw(bt)
    return EInvoice(
        raw=raw,
        invoice=_invoice(bt, raw),
        flavor=flavor,
        level=_level(str(bt.get("BT-24") or "")),
        type_code=_str(bt.get("BT-3")),
    )


def _first_line(exc: Exception) -> str:
    """Le message de validation XSD cite l'élément fautif, pas sa valeur ; on garde la 1re ligne."""
    text = str(exc)
    element = ELEMENT.search(text)
    if element:
        return f"élément {element.group(1)} refusé (valeur masquée)"
    lines = text.strip().splitlines()
    return QUOTED.sub("'…'", lines[0])[:200] if lines else type(exc).__name__


ELEMENT = re.compile(r"Element '(?:\{[^}]*\})?([^']+)'")


QUOTED = re.compile(r"'[^']*'")
"""Valeurs citées par libxml2 (« 'FR76…' is not a valid value ») : jamais dans un message."""


def _level(guideline: str) -> str:
    for name in ("minimum", "basicwl", "basic", "extended"):
        if name in guideline.lower():
            return name
    return "en16931"


def _str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


REVERSE_CHARGE_CATEGORIES = frozenset({"AE", "K"})
"""Autoliquidation (AE) et livraison intracommunautaire (K) : l'acheteur déclare la TVA."""
SIREN_SCHEME = "0002"
SIRET_SCHEME = "0009"


def _address(data: Any) -> str | None:
    data = data if isinstance(data, dict) else {}
    lines = [data.get(k) for k in ("addr_l1", "addr_l2", "addr_l3")]
    town = " ".join(x for x in (_str(data.get("postcode")), _str(data.get("city"))) if x)
    address = ", ".join(x for x in [*(_str(v) for v in lines), town or None] if x)
    return address or None


def _party(data: Any, iban: str | None = None) -> RawParty:
    data = data if isinstance(data, dict) else {}
    legal = _str(data.get("legal_identifier"))
    scheme = _str(data.get("legal_identifier_schemeid"))
    digits = re.sub(r"\D", "", legal or "") or None
    # La longueur prime sur le schéma : des factures réelles déclarent « 0002 » (SIREN) sur un SIRET.
    siren = siret = None
    french = scheme in (None, SIREN_SCHEME, SIRET_SCHEME)
    if digits and french and len(digits) == 14:
        siret = digits
    elif digits and french and len(digits) == 9:
        siren = digits
    return RawParty(
        name=_str(data.get("name")),
        address=_address(data),
        vat_id=_str(data.get("vat_identifier")),
        iban=iban,
        siren=siren or (siret[:9] if siret else None),
        siret=siret,
    )


def _raw(bt: dict[str, Any]) -> RawInvoice:
    taxes = [t for t in bt.get("BG-23") or [] if isinstance(t, dict)]
    lines = [line for line in bt.get("BG-25") or [] if isinstance(line, dict)]
    return RawInvoice(
        invoice_number=_str(bt.get("BT-1")),
        invoice_date=_str(bt.get("BT-2")),
        due_date=_str(bt.get("BT-9")),
        currency=_str(bt.get("BT-5")),
        vendor=_party(bt.get("BG-4"), iban=_str(bt.get("BT-84"))),
        customer=_party(bt.get("BG-7")),
        subtotal=_str(bt.get("BT-109")),
        tax_rate=_str(taxes[0].get("BT-119")) if len(taxes) == 1 else None,
        tax_amount=_str(bt.get("BT-110")),
        total=_str(bt.get("BT-112")),
        purchase_order=_str(bt.get("BT-13")),
        refers_to=next(
            (_str(p.get("BT-25")) for p in bt.get("BG-3") or [] if isinstance(p, dict)), None
        ),
        vat_breakdown=[
            RawVatLine(
                base=_str(t.get("BT-116")), rate=_str(t.get("BT-119")), amount=_str(t.get("BT-117"))
            )
            for t in taxes
        ],
        discount=_str(bt.get("BT-107")),
        discount_reason=" ; ".join(
            reason
            for a in bt.get("BG-20") or []
            if isinstance(a, dict) and (reason := _str(a.get("reason")))
        )
        or None,
        charges=_str(bt.get("BT-108")),
        prepaid=_str(bt.get("BT-113")),
        amount_due=_str(bt.get("BT-115")),
        reverse_charge=next(
            (
                f"catégorie de TVA {t.get('BT-118')}"
                for t in taxes
                if _str(t.get("BT-118")) in REVERSE_CHARGE_CATEGORIES
            ),
            None,
        ),
        delivery_address=_address(
            (bt.get("BG-13") or {}).get("address", bt.get("BG-13"))
            if isinstance(bt.get("BG-13"), dict)
            else None
        ),
        line_items=[
            RawLineItem(
                description=_str(line.get("BT-153")),
                quantity=_str(line.get("BT-129")),
                unit_price=_unit_price(line.get("BT-146"), line.get("BT-149")),
                discount=_line_allowances(line, "BG-27"),
                charge=_line_allowances(line, "BG-28"),
                amount=_str(line.get("BT-131")),
            )
            for line in lines
        ],
    )


def _line_allowances(line: dict[str, Any], group: str) -> str | None:
    """Somme des remises (BG-27, BT-136) ou des frais (BG-28, BT-141) de la ligne ; le montant
    est sous la clé « amount » du parseur."""
    amounts = [
        _decimal(_str(a.get("amount"))) for a in line.get(group) or [] if isinstance(a, dict)
    ]
    found = [a for a in amounts if a is not None]
    return str(sum(found, Decimal(0))) if found else None


def _unit_price(price: Any, base_quantity: Any) -> str | None:
    """Prix net (BT-146) pour une quantité de base (BT-149) : ramené à l'unité."""
    text, base = _str(price), _str(base_quantity)
    if text is None or base is None:
        return text
    divisor = _decimal(base)
    if divisor is None or divisor in (0, 1):
        return text
    value = _decimal(text)
    return None if value is None else str(value / divisor)


def _decimal(text: str | None) -> Decimal | None:
    if text is None:
        return None
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise EInvoiceError("XML : montant illisible") from exc


def _date(text: str | None) -> date | None:
    if text is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise EInvoiceError("XML : date illisible") from exc


def _note(bt: dict[str, Any], subject: str) -> str | None:
    """Note du document (BG-1) au code de sujet donné (BT-21, UNTDID 4451) : PMD pénalités de
    retard, PMT indemnité forfaitaire, AAB escompte, ABL mentions légales (RCS)."""
    texts = [
        _str(n.get("BT-22"))
        for n in bt.get("BG-1") or []
        if isinstance(n, dict) and _str(n.get("BT-21")) == subject
    ]
    found = [t for t in texts if t]
    return " ".join(found) if found else None


def _fee(text: str | None) -> Decimal | None:
    """Montant suivi de €, EUR ou euros : « (art. D. 441-5) : 40 € » donne 40, pas 441."""
    found = re.search(r"(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur(?:os?)?\b)", text or "", re.I)
    return Decimal(found.group(1).replace(",", ".")) if found else None


def _clean(party: RawParty) -> Party:
    def compact(text: str | None) -> str | None:
        return re.sub(r"\s", "", text).upper() if text else None

    return Party(
        name=party.name,
        address=party.address,
        vat_id=compact(party.vat_id),
        iban=compact(party.iban),
        siren=party.siren,
        siret=party.siret,
    )


def _invoice(bt: dict[str, Any], raw: RawInvoice) -> Invoice:
    return Invoice(
        invoice_number=raw.invoice_number,
        invoice_date=_date(raw.invoice_date),
        due_date=_date(raw.due_date),
        currency=raw.currency.upper() if raw.currency else None,
        vendor=_clean(raw.vendor).model_copy(update={"rcs": _note(bt, "ABL")}),
        customer=_clean(raw.customer),
        subtotal=_decimal(raw.subtotal),
        tax_rate=_decimal(raw.tax_rate),
        tax_amount=_decimal(raw.tax_amount),
        total=_decimal(raw.total),
        purchase_order=raw.purchase_order,
        document_type=DOCUMENT_TYPES.get(_str(bt.get("BT-3")) or ""),
        reverse_charge=True if raw.reverse_charge else None,
        refers_to=raw.refers_to,
        vat_breakdown=[
            VatLine(base=_decimal(v.base), rate=_decimal(v.rate), amount=_decimal(v.amount))
            for v in raw.vat_breakdown
        ],
        discount=_decimal(raw.discount),
        discount_reason=raw.discount_reason,
        charges=_decimal(raw.charges),
        prepaid=_decimal(raw.prepaid),
        amount_due=_decimal(raw.amount_due),
        late_penalty=_note(bt, "PMD"),
        early_payment_discount=_note(bt, "AAB"),
        recovery_fee=_fee(_note(bt, "PMT")),
        delivery_address=raw.delivery_address,
        line_items=[
            LineItem(
                description=line.description,
                quantity=_decimal(line.quantity),
                unit_price=_decimal(line.unit_price),
                discount=_decimal(line.discount),
                charge=_decimal(line.charge),
                amount=_decimal(line.amount),
            )
            for line in raw.line_items
        ],
    )
