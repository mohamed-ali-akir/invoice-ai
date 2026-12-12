"""Factures électroniques (GRILLE.md, A1) : Factur-X, CII et UBL lus sans LLM, XML hostile refusé."""

from __future__ import annotations

import tracemalloc
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from facturx import generate_from_binary

from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.models import RawInvoice
from invoice_ai.domain.rules import RuleContext
from invoice_ai.einvoice import (
    XML_MAX_BYTES,
    EInvoiceError,
    embedded_xml,
    parse_xml,
    read_einvoice,
)
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.pipeline import Result, process_document
from invoice_ai.storage.db import Store
from invoice_ai.worker import Worker
from tests.einvoice_samples import (
    DEFAULT,
    Sample,
    cii_xml,
    facturx_pdf,
    flate_bomb_pdf,
    text_pdf,
    ubl_xml,
    visible_pdf,
)
from tests.helpers import text_layer

CONTEXT = RuleContext(today=date(2026, 2, 1))


class NoLlm:
    """Le XML fait foi : tout appel au modèle est une faute."""

    def extract(self, document: OcrDocument) -> RawInvoice:
        raise AssertionError("le LLM ne doit pas être appelé pour une facture structurée")


def run(path: Path) -> Result:
    return process_document(path, loader=text_layer, extractor=NoLlm(), context=CONTEXT)


def assert_read_as_written(result: Result, s: Sample = DEFAULT) -> None:
    invoice = result.invoice
    assert invoice is not None, result.error
    assert invoice.invoice_number == s.number
    assert invoice.invoice_date == date(2026, 1, 15)
    assert invoice.due_date == date(2026, 2, 14)
    assert invoice.currency == "EUR"
    assert invoice.vendor.name == s.vendor
    assert invoice.vendor.vat_id == s.vendor_vat
    assert invoice.vendor.iban == s.iban
    assert invoice.customer.name == s.customer
    assert (invoice.subtotal, invoice.tax_amount, invoice.total) == (
        Decimal("1000.00"),
        Decimal("200.00"),
        Decimal("1200.00"),
    )
    assert invoice.tax_rate == Decimal("20.00")
    assert [line.amount for line in invoice.line_items] == [Decimal("1000.00")]
    assert result.field_confidence()["total"] == 1.0


@pytest.mark.grille("A1", "facturx_embarque")
def test_facturx_pdf_is_read_from_its_embedded_xml(tmp_path: Path) -> None:
    result = run(facturx_pdf(tmp_path / "fx.pdf"))
    assert_read_as_written(result)
    assert result.structured == "xml:factur-x/en16931"
    assert result.status == "approved", result.issues


@pytest.mark.grille("A1", "cii_seul")
def test_cii_file_alone_is_read(tmp_path: Path) -> None:
    path = tmp_path / "facture.xml"
    path.write_bytes(cii_xml())
    result = run(path)
    assert_read_as_written(result)
    assert result.status == "approved", result.issues


@pytest.mark.grille("A1", "ubl_seul")
def test_ubl_file_alone_is_read(tmp_path: Path) -> None:
    path = tmp_path / "facture.xml"
    path.write_bytes(ubl_xml())
    result = run(path)
    assert_read_as_written(result)
    assert result.structured == "xml:ubl/en16931"


@pytest.mark.grille("A1", "sans_llm")
def test_no_model_call_for_any_structured_format(tmp_path: Path) -> None:
    xml = tmp_path / "c.xml"
    xml.write_bytes(cii_xml())
    for path in (facturx_pdf(tmp_path / "fx.pdf"), xml):
        result = run(path)  # NoLlm lève si le modèle est appelé
        assert result.timings.get("extraction") is None
        assert result.status != "failed"


@pytest.mark.grille("A1", "ecart_xml_visible")
@pytest.mark.parametrize(
    ("shown", "field"),
    [
        (Sample().but(iban="FR7610107001011234567890129"), "vendor.iban"),
        (Sample().but(unit_price=Decimal("600.00")), "total"),
        (Sample().but(vendor_vat="FR83404833048"), "vendor.vat_id"),
    ],
)
def test_xml_contradicting_the_visible_pdf_goes_to_review(
    tmp_path: Path, shown: Sample, field: str
) -> None:
    result = run(facturx_pdf(tmp_path / "fx.pdf", shown=shown))
    mismatches = [i for i in result.issues if i.code == "xml_visible_mismatch"]
    assert [i.field for i in mismatches] == [field]
    assert all(i.severity == "error" for i in mismatches)
    assert result.status == "needs_review"


def test_credit_note_is_never_approved_silently(tmp_path: Path) -> None:
    path = tmp_path / "avoir.xml"
    path.write_bytes(cii_xml(Sample().but(type_code="381")))
    result = run(path)
    assert any(i.code == "credit_note" for i in result.issues)
    assert result.status == "needs_review"


XXE = b"""<?xml version="1.0"?>
<!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>
<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100">&x;</rsm:CrossIndustryInvoice>"""

LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
<!ENTITY lol9 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">]>
<lolz>&lol9;</lolz>"""


def hostile_then_valid(tmp_path: Path, hostile: bytes) -> tuple[str, str | None, str]:
    """Le XML hostile est refusé, et le travailleur traite encore le document suivant."""
    store = Store(tmp_path / "db.sqlite3")
    files = tmp_path / "files"
    for name, data in (("hostile.xml", hostile), ("bonne.xml", cii_xml())):
        source = tmp_path / name
        source.write_bytes(data)
        store.add_document(source, files)
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=NoLlm(),
        model="m",
        today=lambda: date(2026, 2, 1),
    )
    assert worker.process_one() and worker.process_one()
    first, second = store.get(1), store.get(2)
    assert first is not None and second is not None
    # Le document valide est lu (fournisseur inconnu : révision, pas échec).
    return first.status, first.error, second.status


@pytest.mark.grille("A1", "xxe")
def test_external_entity_is_refused_without_killing_the_worker(tmp_path: Path) -> None:
    status, error, next_status = hostile_then_valid(tmp_path, XXE)
    assert status == "failed" and "DOCTYPE" in (error or "")
    assert "root:" not in (error or "")
    assert next_status == "needs_review"
    with pytest.raises(EInvoiceError):
        parse_xml(XXE.replace(b'<?xml version="1.0"?>', b'<?xml version="1.0"?>\n'))


@pytest.mark.grille("A1", "billion_laughs")
def test_entity_expansion_is_refused_without_killing_the_worker(tmp_path: Path) -> None:
    status, error, next_status = hostile_then_valid(tmp_path, LAUGHS)
    assert status == "failed" and "DOCTYPE" in (error or "")
    assert next_status == "needs_review"


@pytest.mark.grille("A1", "xml_trop_gros")
def test_oversized_xml_is_refused_before_parsing(tmp_path: Path) -> None:
    huge = cii_xml().replace(b"<ram:Name>Conseil", b"<ram:Name>" + b"x" * XML_MAX_BYTES)
    status, error, next_status = hostile_then_valid(tmp_path, huge)
    assert status == "failed" and "trop gros" in (error or "")
    assert next_status == "needs_review"
    with pytest.raises(EInvoiceError, match="UTF-8"):
        parse_xml(cii_xml().decode().encode("utf-16"))


@pytest.mark.grille("A1", "schema_valide")
def test_xml_outside_its_schema_is_refused() -> None:
    without_number = cii_xml().replace(b"<ram:ID>FA-2026-0042</ram:ID>", b"")
    with pytest.raises(EInvoiceError, match="schéma"):
        read_einvoice(without_number)
    misplaced = cii_xml().replace(b"<ram:TypeCode>380</ram:TypeCode>", b"")
    with pytest.raises(EInvoiceError, match="schéma"):
        read_einvoice(misplaced)
    with pytest.raises(EInvoiceError, match="mal formé"):
        read_einvoice(b"<rsm:CrossIndustryInvoice")
    assert read_einvoice(cii_xml()).level == "en16931"


@pytest.mark.grille("A1", "memes_regles")
def test_structured_invoices_go_through_the_same_rules(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite3")
    files = tmp_path / "files"
    first, again = tmp_path / "a.xml", tmp_path / "b.pdf"
    first.write_bytes(cii_xml())
    facturx_pdf(again)  # même fournisseur, même numéro : un doublon sous une autre forme
    store.add_document(first, files)
    store.add_document(again, files)
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=NoLlm(),
        model="m",
        today=lambda: date(2026, 2, 1),
    )
    assert worker.process_one() and worker.process_one()
    # Fournisseur inconnu : son IBAN est signalé, comme pour une facture lue par le LLM.
    first_stored = store.extraction(1)
    assert first_stored is not None
    assert "new_vendor_iban" in {i.code for i in first_stored.issues}
    stored = store.extraction(2)
    assert stored is not None
    assert "duplicate" in {i.code for i in stored.issues}
    row = store.get(2)
    assert row is not None and row.status == "needs_review"
    # Facture sans IBAN lisible ni total : les règles ordinaires la retiennent aussi.
    bare = tmp_path / "c.xml"
    bare.write_bytes(cii_xml(Sample().but(number="FA-2026-0043", issue="20990101")))
    result = run(bare)
    assert result.status == "needs_review"


# Défauts trouvés par la relecture neuve du 12/12/2026 : chacun est figé ici.


@pytest.mark.grille("A1", "xml_trop_gros")
def test_decompression_bomb_in_attachment_is_refused_without_inflating_it(tmp_path: Path) -> None:
    bomb = flate_bomb_pdf(tmp_path / "bombe.pdf", 64 * 1024 * 1024)
    assert bomb.stat().st_size < 200_000
    tracemalloc.start()
    try:
        with pytest.raises(EInvoiceError, match="trop gros"):
            embedded_xml(bomb)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * XML_MAX_BYTES, f"pic {peak} octets : la pièce jointe a été décompressée"


@pytest.mark.grille("A1", "ecart_xml_visible")
def test_total_must_sit_on_a_total_line_not_anywhere_on_the_page(tmp_path: Path) -> None:
    """Page honnête à 1 200,00 ; XML falsifié à 75 002,00, nombre qui n'apparaît que dans le
    code postal. Sans étiquette TTC, tout nombre de la page passait pour le total."""
    forged = DEFAULT.but(quantity=Decimal("1"), unit_price=Decimal("62501.67"))
    assert forged.total == Decimal("75002.00")
    lines = [
        "Facture FA-2026-0042",
        "Blanchet SAS - 12 rue de la Paix, 75002 Paris",
        "TVA intracommunautaire : FR40303265045",
        "Total : 1 200,00 EUR",
        "IBAN : FR76 3000 6000 0112 3456 7890 189",
    ]
    result = run(text_pdf(tmp_path / "fx.pdf", lines, xml_from=forged))
    assert result.status != "approved", result.issues
    assert "total" in {i.field for i in result.issues if i.code == "xml_visible_mismatch"}


@pytest.mark.grille("A1", "ecart_xml_visible")
def test_a_date_on_a_payable_line_does_not_count_as_the_total(tmp_path: Path) -> None:
    forged = DEFAULT.but(quantity=Decimal("1"), unit_price=Decimal("1688.33"))
    assert forged.total == Decimal("2026.00")
    lines = [
        "Facture FA-2026-0042",
        "TVA intracommunautaire : FR40303265045",
        "Total TTC : 1 200,00 EUR",
        "Net a payer avant le 14/02/2026",
        "IBAN : FR76 3000 6000 0112 3456 7890 189",
    ]
    result = run(text_pdf(tmp_path / "fx.pdf", lines, xml_from=forged))
    assert result.status != "approved", result.issues
    assert "total" in {i.field for i in result.issues if i.code == "xml_visible_mismatch"}


def test_page_without_any_total_line_goes_to_review(tmp_path: Path) -> None:
    lines = [
        "Facture FA-2026-0042",
        "FR40303265045",
        "1 200,00",
        "FR76 3000 6000 0112 3456 7890 189",
    ]
    result = run(text_pdf(tmp_path / "fx.pdf", lines))
    assert result.status == "needs_review"
    assert "xml_visible_total_unlabelled" in {i.code for i in result.issues}


@pytest.mark.grille("A1", "memes_regles")
def test_currency_rule_applies_to_structured_invoices(tmp_path: Path) -> None:
    xml = cii_xml().replace(b">EUR<", b">USD<").replace(b'currencyID="EUR"', b'currencyID="USD"')
    path = tmp_path / "fx.pdf"

    path.write_bytes(generate_from_binary(visible_pdf(DEFAULT), xml, check_xsd=True))
    result = run(path)
    assert result.invoice is not None and result.invoice.currency == "USD"
    assert result.status != "approved", result.issues


@pytest.mark.grille("A1", "xxe")
def test_utf16_xml_cannot_slip_a_doctype_past_the_filter() -> None:
    hostile = XXE.decode().replace('<?xml version="1.0"?>', "").encode("utf-16-le")
    with pytest.raises(EInvoiceError):
        parse_xml(hostile)
    with pytest.raises(EInvoiceError):
        parse_xml(cii_xml().decode().encode("utf-16-le"))


def test_schema_error_message_does_not_quote_invoice_values() -> None:
    bad = cii_xml().replace(
        b"<ram:ChargeAmount>500.00</ram:ChargeAmount>",
        b"<ram:ChargeAmount>FR76SECRET</ram:ChargeAmount>",
    )
    with pytest.raises(EInvoiceError) as caught:
        read_einvoice(bad)
    assert "FR76SECRET" not in str(caught.value)
    assert "ChargeAmount" in str(caught.value)
