from datetime import date
from decimal import Decimal

import pytest

from invoice_ai.domain.models import Language, RawInvoice, RawLineItem, RawParty
from invoice_ai.domain.normalize import (
    compact_id,
    currency_from_amount,
    normalize,
    parse_amount,
    parse_currency,
    parse_date,
    parse_rate,
)


@pytest.mark.parametrize(
    ("text", "language", "expected"),
    [
        ("1 234,56 €", "fr", "1234.56"),
        ("1.234,56", None, "1234.56"),
        ("1,234.56", None, "1234.56"),
        ("£1,076.98", "en", "1076.98"),
        ("1234.56 EUR", None, "1234.56"),
        ("EUR 1234,5", None, "1234.5"),
        ("12,00", "fr", "12.00"),
        ("1,234", "en", "1234"),
        ("1.234", "fr", "1234"),
        ("0,125", "fr", "0.125"),
        ("0.125", "en", "0.125"),
        ("1'234.50", "en", "1234.50"),
        ("− 1 200,00 €", "fr", "-1200.00"),
        ("1 234,56 €", "fr", "1234.56"),
        ("CA$1,200.00", "en", "1200.00"),
        ("1 234,56 € TTC", "fr", "1234.56"),
        ("1.234.567,00", None, "1234567.00"),
        ("1,234,567", None, "1234567"),
        ("-15,50 €", "fr", "-15.50"),
        ("(12.00)", "en", "-12.00"),
        ("$0.99", "en", "0.99"),
    ],
)
def test_parse_amount(text: str, language: str | None, expected: str) -> None:
    parsed = parse_amount(text, language)
    assert parsed.value == Decimal(expected)
    assert not parsed.ambiguous
    assert parsed.error is None


@pytest.mark.parametrize(
    ("text", "language", "reading"),
    [
        ("1,234", None, "1234"),
        ("1.234", None, "1234"),
        ("1,234", "fr", "1.234"),
        ("1.234", "en", "1.234"),
        ("€ 1.234", "en", "1.234"),
    ],
)
def test_single_separator_before_three_digits_is_ambiguous(
    text: str, language: Language | None, reading: str
) -> None:
    parsed = parse_amount(text, language)
    assert parsed.ambiguous
    assert parsed.value == Decimal(reading)


@pytest.mark.parametrize(
    "text",
    [
        "abc",
        "€",
        "--",
        "Net 30: 1,200.00",
        "TVA 20% 240,00",
        "2 x 10,00 €",
        "1O0,00",
        "l00,00",
        "12 34,00",
        "1.23.4",
        "1,234,56.00",
    ],
)
def test_unreadable_amount_is_an_error(text: str) -> None:
    parsed = parse_amount(text)
    assert parsed.value is None
    assert parsed.error


def test_empty_amount_is_simply_absent() -> None:
    assert parse_amount(None).value is None
    assert parse_amount("  ").error is None


@pytest.mark.parametrize(
    ("text", "language", "currency", "expected"),
    [
        ("2026-03-04", None, None, date(2026, 3, 4)),
        ("04/03/2026", "fr", "EUR", date(2026, 3, 4)),
        ("4.3.26", "fr", None, date(2026, 3, 4)),
        ("25/12/2026", "en", "USD", date(2026, 12, 25)),
        ("12/25/2026", "en", "USD", date(2026, 12, 25)),
        ("March 4, 2026", "en", None, date(2026, 3, 4)),
        ("4 March 2026", "en", None, date(2026, 3, 4)),
        ("1er mars 2026", "fr", None, date(2026, 3, 1)),
        ("15 février 2026", "fr", None, date(2026, 2, 15)),
        ("Dec. 1st, 2026", "en", None, date(2026, 12, 1)),
        ("05/05/2026", "en", "USD", date(2026, 5, 5)),
    ],
)
def test_parse_date_unambiguous(
    text: str, language: str | None, currency: str | None, expected: date
) -> None:
    parsed = parse_date(text, language, currency)
    assert parsed.value == expected
    assert not parsed.ambiguous


def test_numeric_date_in_english_document_is_ambiguous() -> None:
    us = parse_date("03/04/2026", "en", "USD")
    assert us.value == date(2026, 3, 4) and us.ambiguous
    gb = parse_date("03/04/2026", "en", "GBP")
    assert gb.value == date(2026, 4, 3) and gb.ambiguous
    unknown = parse_date("03/04/2026")
    assert unknown.ambiguous


def test_numeric_date_in_french_document_is_day_first() -> None:
    parsed = parse_date("03/04/2026", "fr", "USD")
    assert parsed.value == date(2026, 4, 3)
    assert not parsed.ambiguous


@pytest.mark.parametrize("text", ["31/02/2026", "demain", "2026-13-01"])
def test_impossible_date_is_an_error(text: str) -> None:
    parsed = parse_date(text, "fr")
    assert parsed.value is None
    assert parsed.error


@pytest.mark.parametrize(
    ("text", "expected"),
    [("€", "EUR"), ("eur", "EUR"), ("£", "GBP"), ("$", "USD"), ("euros", "EUR"), ("CHF", "CHF")],
)
def test_parse_currency(text: str, expected: str) -> None:
    assert parse_currency(text).code == expected


@pytest.mark.parametrize(
    ("text", "code", "shared"),
    [
        ("CA$1,200.00", "CAD", None),
        ("A$50.00", "AUD", None),
        ("HK$9.00", "HKD", None),
        ("$12.00", "USD", "$"),
        ("¥1200", "JPY", "¥"),
        ("1234.56 CHF", "CHF", None),
    ],
)
def test_currency_from_amount(text: str, code: str, shared: str | None) -> None:
    currency = currency_from_amount(text)
    assert (currency.code, currency.shared_symbol) == (code, shared)


def test_bare_dollar_is_noted_and_yen_is_flagged() -> None:
    dollar = normalize(RawInvoice(language="en", total="$12.00"))
    assert [(i.code, i.severity) for i in dollar.issues] == [("shared_currency_symbol", "info")]
    yen = normalize(RawInvoice(language="en", total="¥1200"))
    assert [(i.code, i.severity) for i in yen.issues] == [("shared_currency_symbol", "warning")]


def test_tax_exemption_is_a_zero_rate() -> None:
    assert parse_rate("VAT exempt").value == Decimal(0)
    assert parse_rate("TVA non applicable, art. 293 B du CGI").value == Decimal(0)
    assert normalize(RawInvoice(tax_rate="Exonéré")).issues == []


def test_rate_and_identifiers() -> None:
    assert parse_rate("TVA 5,5 %").value == Decimal("5.5")
    assert parse_rate("VAT 20%").value == Decimal(20)
    assert compact_id("fr 12 345 678 901") == "FR12345678901"
    assert compact_id("  ") is None


def test_normalize_full_invoice_collects_issues() -> None:
    raw = RawInvoice(
        language="en",
        invoice_number=" INV-001 ",
        invoice_date="03/04/2026",
        currency=None,
        vendor=RawParty(name="Acme Ltd", vat_id="gb 980 7806 84"),
        subtotal="£100.00",
        tax_rate="20 %",
        tax_amount="£20.00",
        total="£120.00",
        line_items=[RawLineItem(description="x", quantity="2", unit_price="£50.00", amount="oops")],
    )
    result = normalize(raw)
    inv = result.invoice
    assert inv.invoice_number == "INV-001"
    assert inv.currency == "GBP"
    assert inv.total == Decimal("120.00")
    assert inv.vendor.vat_id == "GB980780684"
    assert inv.invoice_date == date(2026, 4, 3)
    codes = {(i.code, i.field) for i in result.issues}
    assert codes == {
        ("ambiguous_date", "invoice_date"),
        ("unparseable_amount", "line_items.0.amount"),
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("VAT No GB557616907", "GB557616907"),
        ("N° TVA : FR 76 753645563", "FR76753645563"),
        ("IBAN : FR15 0961 7733 6717", "FR15096177336717"),
        ("TVA intracommunautaire FR76753645563", "FR76753645563"),
    ],
)
def test_compact_id_drops_copied_label(text: str, expected: str) -> None:
    assert compact_id(text) == expected


def test_norwegian_vat_prefix_is_not_taken_for_a_label() -> None:
    assert compact_id("VAT NO123456789MVA") == "NO123456789MVA"
