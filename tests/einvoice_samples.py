"""Générateur de factures électroniques de test : CII (Factur-X EN 16931), UBL 2.1 et PDF Factur-X.

Le CII est écrit à la main d'après la norme ; l'UBL en est dérivé par la bibliothèque `factur-x`
(lecture en BT puis génération UBL) ; le PDF Factur-X est un PDF reportlab auquel
`facturx.generate_from_binary` joint le XML. Chaque sortie passe le schéma XSD de son format.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from facturx import generate_from_binary, generate_xml, parse_ubl_cii_xml
from lxml import etree
from reportlab.pdfgen import canvas


@dataclass(frozen=True)
class Sample:
    number: str = "FA-2026-0042"
    issue: str = "20260115"
    due: str = "20260214"
    type_code: str = "380"
    vendor: str = "Blanchet SAS"
    vendor_vat: str = "FR40303265045"
    iban: str = "FR7630006000011234567890189"
    customer: str = "Acme France"
    quantity: Decimal = Decimal("2")
    unit_price: Decimal = Decimal("500.00")
    rate: Decimal = Decimal("20.00")

    @property
    def subtotal(self) -> Decimal:
        return (self.quantity * self.unit_price).quantize(Decimal("0.01"))

    @property
    def tax(self) -> Decimal:
        return (self.subtotal * self.rate / 100).quantize(Decimal("0.01"))

    @property
    def total(self) -> Decimal:
        return self.subtotal + self.tax

    def but(self, **changes: object) -> Sample:
        return replace(self, **changes)  # type: ignore[arg-type]


DEFAULT = Sample()

NS = (
    'xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100" '
    'xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100" '
    'xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100" '
    'xmlns:qdt="urn:un:unece:uncefact:data:standard:QualifiedDataType:100"'
)


def cii_xml(s: Sample = DEFAULT) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossIndustryInvoice {NS}>
  <rsm:ExchangedDocumentContext>
    <ram:GuidelineSpecifiedDocumentContextParameter><ram:ID>urn:cen.eu:en16931:2017</ram:ID></ram:GuidelineSpecifiedDocumentContextParameter>
  </rsm:ExchangedDocumentContext>
  <rsm:ExchangedDocument>
    <ram:ID>{s.number}</ram:ID>
    <ram:TypeCode>{s.type_code}</ram:TypeCode>
    <ram:IssueDateTime><udt:DateTimeString format="102">{s.issue}</udt:DateTimeString></ram:IssueDateTime>
  </rsm:ExchangedDocument>
  <rsm:SupplyChainTradeTransaction>
    <ram:IncludedSupplyChainTradeLineItem>
      <ram:AssociatedDocumentLineDocument><ram:LineID>1</ram:LineID></ram:AssociatedDocumentLineDocument>
      <ram:SpecifiedTradeProduct><ram:Name>Conseil</ram:Name></ram:SpecifiedTradeProduct>
      <ram:SpecifiedLineTradeAgreement><ram:NetPriceProductTradePrice><ram:ChargeAmount>{s.unit_price}</ram:ChargeAmount></ram:NetPriceProductTradePrice></ram:SpecifiedLineTradeAgreement>
      <ram:SpecifiedLineTradeDelivery><ram:BilledQuantity unitCode="C62">{s.quantity}</ram:BilledQuantity></ram:SpecifiedLineTradeDelivery>
      <ram:SpecifiedLineTradeSettlement>
        <ram:ApplicableTradeTax><ram:TypeCode>VAT</ram:TypeCode><ram:CategoryCode>S</ram:CategoryCode><ram:RateApplicablePercent>{s.rate}</ram:RateApplicablePercent></ram:ApplicableTradeTax>
        <ram:SpecifiedTradeSettlementLineMonetarySummation><ram:LineTotalAmount>{s.subtotal}</ram:LineTotalAmount></ram:SpecifiedTradeSettlementLineMonetarySummation>
      </ram:SpecifiedLineTradeSettlement>
    </ram:IncludedSupplyChainTradeLineItem>
    <ram:ApplicableHeaderTradeAgreement>
      <ram:SellerTradeParty>
        <ram:Name>{s.vendor}</ram:Name>
        <ram:PostalTradeAddress><ram:PostcodeCode>75002</ram:PostcodeCode><ram:LineOne>12 rue de la Paix</ram:LineOne><ram:CityName>Paris</ram:CityName><ram:CountryID>FR</ram:CountryID></ram:PostalTradeAddress>
        <ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">{s.vendor_vat}</ram:ID></ram:SpecifiedTaxRegistration>
      </ram:SellerTradeParty>
      <ram:BuyerTradeParty>
        <ram:Name>{s.customer}</ram:Name>
        <ram:PostalTradeAddress><ram:PostcodeCode>69001</ram:PostcodeCode><ram:LineOne>3 quai Saint-Antoine</ram:LineOne><ram:CityName>Lyon</ram:CityName><ram:CountryID>FR</ram:CountryID></ram:PostalTradeAddress>
      </ram:BuyerTradeParty>
    </ram:ApplicableHeaderTradeAgreement>
    <ram:ApplicableHeaderTradeDelivery/>
    <ram:ApplicableHeaderTradeSettlement>
      <ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>
      <ram:SpecifiedTradeSettlementPaymentMeans>
        <ram:TypeCode>58</ram:TypeCode>
        <ram:PayeePartyCreditorFinancialAccount><ram:IBANID>{s.iban}</ram:IBANID></ram:PayeePartyCreditorFinancialAccount>
      </ram:SpecifiedTradeSettlementPaymentMeans>
      <ram:ApplicableTradeTax><ram:CalculatedAmount>{s.tax}</ram:CalculatedAmount><ram:TypeCode>VAT</ram:TypeCode><ram:BasisAmount>{s.subtotal}</ram:BasisAmount><ram:CategoryCode>S</ram:CategoryCode><ram:RateApplicablePercent>{s.rate}</ram:RateApplicablePercent></ram:ApplicableTradeTax>
      <ram:SpecifiedTradePaymentTerms><ram:DueDateDateTime><udt:DateTimeString format="102">{s.due}</udt:DateTimeString></ram:DueDateDateTime></ram:SpecifiedTradePaymentTerms>
      <ram:SpecifiedTradeSettlementHeaderMonetarySummation>
        <ram:LineTotalAmount>{s.subtotal}</ram:LineTotalAmount>
        <ram:TaxBasisTotalAmount>{s.subtotal}</ram:TaxBasisTotalAmount>
        <ram:TaxTotalAmount currencyID="EUR">{s.tax}</ram:TaxTotalAmount>
        <ram:GrandTotalAmount>{s.total}</ram:GrandTotalAmount>
        <ram:DuePayableAmount>{s.total}</ram:DuePayableAmount>
      </ram:SpecifiedTradeSettlementHeaderMonetarySummation>
    </ram:ApplicableHeaderTradeSettlement>
  </rsm:SupplyChainTradeTransaction>
</rsm:CrossIndustryInvoice>
""".encode()


def ubl_xml(s: Sample = DEFAULT) -> bytes:
    data = parse_ubl_cii_xml(etree.fromstring(cii_xml(s)), date_as="string", float_as="string")
    out = generate_xml(data, flavor="ubl-2.1", check_schematron=False)
    return out if isinstance(out, bytes) else str(out).encode()


def french(amount: Decimal) -> str:
    whole, cents = f"{amount:.2f}".split(".")
    return f"{int(whole):,}".replace(",", " ") + "," + cents


def visible_pdf(s: Sample) -> bytes:
    """Le texte que l'œil lit sur la facture (peut différer du XML : c'est le but de certains
    tests)."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    iban = " ".join(s.iban[i : i + 4] for i in range(0, len(s.iban), 4))
    lines = [
        f"Facture {s.number}",
        f"{s.vendor} - 12 rue de la Paix, 75002 Paris",
        f"TVA intracommunautaire : {s.vendor_vat}",
        f"Client : {s.customer}",
        f"Total HT : {french(s.subtotal)} EUR",
        f"TVA {s.rate} % : {french(s.tax)} EUR",
        f"Total TTC : {french(s.total)} EUR",
        f"IBAN : {iban}",
    ]
    for i, line in enumerate(lines):
        c.drawString(72, 760 - 22 * i, line)
    c.save()
    return buf.getvalue()


def facturx_pdf(path: Path, xml_from: Sample = DEFAULT, shown: Sample | None = None) -> Path:
    """PDF Factur-X : `shown` est ce que la page montre (par défaut, la même facture)."""
    pdf = generate_from_binary(visible_pdf(shown or xml_from), cii_xml(xml_from), check_xsd=True)
    path.write_bytes(pdf)
    return path


def text_pdf(path: Path, lines: list[str], xml_from: Sample = DEFAULT) -> Path:
    """PDF Factur-X dont la page montre exactement `lines` (cas construits par la relecture)."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i, line in enumerate(lines):
        c.drawString(72, 760 - 22 * i, line)
    c.save()
    path.write_bytes(generate_from_binary(buf.getvalue(), cii_xml(xml_from), check_xsd=True))
    return path


def flate_bomb_pdf(path: Path, size: int) -> Path:
    """PDF dont la pièce jointe `factur-x.xml` est un flux FlateDecode qui se décompresse en `size`
    octets de zéros (bombe de décompression : environ 1000 fois sa taille compressée)."""
    import zlib

    packer = zlib.compressobj(9)
    chunk = b"\0" * (1 << 20)
    comp = b"".join(packer.compress(chunk) for _ in range(size >> 20)) + packer.flush()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R /Names << /EmbeddedFiles << /Names [(factur-x.xml) 4 0 R] >> >> >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
        b"<< /Type /Filespec /F (factur-x.xml) /UF (factur-x.xml) /EF << /F 5 0 R >> >>",
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    offsets.append(len(out))
    out += b"5 0 obj\n<< /Type /EmbeddedFile /Filter /FlateDecode /Length %d >>\nstream\n" % len(
        comp
    )
    out += comp + b"\nendstream\nendobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
    path.write_bytes(bytes(out))
    return path
