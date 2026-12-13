"""A7 : fournisseurs allemands, espagnols, italiens et néerlandais.

Formats de date et de montant de chaque langue ; une date numérique dont jour et mois peuvent
s'échanger est signalée quand la langue ne tranche pas, jamais devinée en silence.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from invoice_ai.domain.models import RawInvoice
from invoice_ai.domain.normalize import normalize, parse_amount, parse_date

FOREIGN = ("de", "es", "it", "nl")


@pytest.mark.grille("A7", "langues_de_es_it_nl")
@pytest.mark.parametrize(
    ("language", "written", "expected"),
    [
        ("de", "04.03.2026", date(2026, 3, 4)),
        ("de", "4. März 2026", date(2026, 3, 4)),
        ("de", "12. Dezember 2026", date(2026, 12, 12)),
        ("es", "04/03/2026", date(2026, 3, 4)),
        ("es", "4 de marzo de 2026", date(2026, 3, 4)),
        ("es", "15 de septiembre de 2026", date(2026, 9, 15)),
        ("it", "04/03/2026", date(2026, 3, 4)),
        ("it", "4 marzo 2026", date(2026, 3, 4)),
        ("it", "1° dicembre 2026", date(2026, 12, 1)),
        ("nl", "04-03-2026", date(2026, 3, 4)),
        ("nl", "4 maart 2026", date(2026, 3, 4)),
        ("nl", "17 oktober 2026", date(2026, 10, 17)),
    ],
)
def test_foreign_dates(language: str, written: str, expected: date) -> None:
    parsed = parse_date(written, language)  # type: ignore[arg-type]
    assert (parsed.value, parsed.ambiguous, parsed.error) == (expected, False, None)


@pytest.mark.grille("A7", "langues_de_es_it_nl")
@pytest.mark.parametrize("language", FOREIGN)
@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("1.234,56 €", Decimal("1234.56")),
        ("1.234", Decimal(1234)),
        ("12,50", Decimal("12.50")),
        ("€ 1.250,00", Decimal("1250.00")),
    ],
)
def test_foreign_amounts(language: str, written: str, expected: Decimal) -> None:
    parsed = parse_amount(written, language)  # type: ignore[arg-type]
    assert (parsed.value, parsed.ambiguous, parsed.error) == (expected, False, None)


@pytest.mark.grille("A7", "langues_de_es_it_nl")
@pytest.mark.parametrize("language", FOREIGN)
def test_foreign_invoice_normalizes_without_guessing(language: str) -> None:
    raw = RawInvoice(
        language=language,  # type: ignore[arg-type]
        invoice_number="2026-17",
        invoice_date="04.03.2026",
        currency="EUR",
        subtotal="1.000,00",
        tax_amount="190,00",
        total="1.190,00",
    )
    result = normalize(raw)
    assert result.invoice.invoice_date == date(2026, 3, 4)
    assert result.invoice.total == Decimal("1190.00")
    assert not [i for i in result.issues if i.code.startswith("ambiguous")]


@pytest.mark.grille("A7", "date_ambigue_signalee")
@pytest.mark.parametrize(
    ("language", "currency"), [(None, None), ("en", "EUR"), ("en", "USD"), ("en", "GBP")]
)
def test_swappable_date_is_flagged_when_language_does_not_decide(
    language: str | None, currency: str | None
) -> None:
    parsed = parse_date("04/03/2026", language, currency)  # type: ignore[arg-type]
    assert parsed.ambiguous
    assert parsed.value in (date(2026, 3, 4), date(2026, 4, 3))


@pytest.mark.grille("A7", "date_ambigue_signalee")
def test_swappable_date_reaches_review_with_its_field() -> None:
    raw = RawInvoice(invoice_number="17", invoice_date="04/03/2026", total="100.00")
    issues = normalize(raw).issues
    assert [(i.code, i.field) for i in issues if i.code == "ambiguous_date"] == [
        ("ambiguous_date", "invoice_date")
    ]


@pytest.mark.grille("A7", "date_ambigue_signalee")
@pytest.mark.parametrize("written", ["13/03/2026", "04/04/2026", "2026-03-04", "4 March 2026"])
def test_unambiguous_date_is_not_flagged(written: str) -> None:
    assert not parse_date(written).ambiguous
