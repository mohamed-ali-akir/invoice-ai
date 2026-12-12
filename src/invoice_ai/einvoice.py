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
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from facturx import parse_ubl_cii_xml, xml_check_xsd
from lxml import etree

from invoice_ai.domain.models import Invoice, LineItem, Party, RawInvoice, RawLineItem, RawParty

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
    """XML Factur-X (ou ZUGFeRD, XRechnung) joint au PDF, s'il y en a un."""
    try:
        pdf = pdfium.PdfDocument(str(path))
    except pdfium.PdfiumError:
        return None  # PDF illisible : le chargeur ordinaire le dira
    try:
        for index in range(pdf.count_attachments()):
            attachment = pdf.get_attachment(index)
            if attachment.get_name().lower() in ATTACHMENT_NAMES:
                data = bytes(attachment.get_data())
                if len(data) > XML_MAX_BYTES:
                    raise EInvoiceError(
                        f"XML trop gros : {len(data)} octets (plafond {XML_MAX_BYTES})"
                    )
                return data
    finally:
        pdf.close()
    return None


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
    text = str(exc).strip().splitlines()
    return text[0][:200] if text else type(exc).__name__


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


def _party(data: Any, iban: str | None = None) -> RawParty:
    data = data if isinstance(data, dict) else {}
    lines = [data.get(k) for k in ("addr_l1", "addr_l2", "addr_l3")]
    town = " ".join(x for x in (_str(data.get("postcode")), _str(data.get("city"))) if x)
    address = ", ".join(x for x in [*(_str(v) for v in lines), town or None] if x)
    return RawParty(
        name=_str(data.get("name")),
        address=address or None,
        vat_id=_str(data.get("vat_identifier")),
        iban=iban,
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
        line_items=[
            RawLineItem(
                description=_str(line.get("BT-153")),
                quantity=_str(line.get("BT-129")),
                unit_price=_str(line.get("BT-146")),
                amount=_str(line.get("BT-131")),
            )
            for line in lines
        ],
    )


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


def _clean(party: RawParty) -> Party:
    def compact(text: str | None) -> str | None:
        return re.sub(r"\s", "", text).upper() if text else None

    return Party(
        name=party.name,
        address=party.address,
        vat_id=compact(party.vat_id),
        iban=compact(party.iban),
    )


def _invoice(bt: dict[str, Any], raw: RawInvoice) -> Invoice:
    return Invoice(
        invoice_number=raw.invoice_number,
        invoice_date=_date(raw.invoice_date),
        due_date=_date(raw.due_date),
        currency=raw.currency.upper() if raw.currency else None,
        vendor=_clean(raw.vendor),
        customer=_clean(raw.customer),
        subtotal=_decimal(raw.subtotal),
        tax_rate=_decimal(raw.tax_rate),
        tax_amount=_decimal(raw.tax_amount),
        total=_decimal(raw.total),
        purchase_order=raw.purchase_order,
        line_items=[
            LineItem(
                description=line.description,
                quantity=_decimal(line.quantity),
                unit_price=_decimal(line.unit_price),
                amount=_decimal(line.amount),
            )
            for line in raw.line_items
        ],
    )
