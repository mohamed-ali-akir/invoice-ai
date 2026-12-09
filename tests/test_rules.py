from datetime import date
from decimal import Decimal

import pytest

from invoice_ai.domain.decision import decide
from invoice_ai.domain.models import Invoice, Issue, LineItem, Party
from invoice_ai.domain.rules import RuleContext, validate

TODAY = date(2026, 6, 15)
CTX = RuleContext(today=TODAY)


def good_invoice(**changes: object) -> Invoice:
    base = Invoice(
        language="fr",
        invoice_number="FAC-00042",
        invoice_date=date(2026, 6, 1),
        due_date=date(2026, 7, 1),
        currency="EUR",
        vendor=Party(name="Durand SAS", vat_id="FR40303265045", iban="FR1420041010050500013M02606"),
        customer=Party(name="Client SA"),
        subtotal=Decimal("150.00"),
        tax_rate=Decimal(20),
        tax_amount=Decimal("30.00"),
        total=Decimal("180.00"),
        line_items=[
            LineItem(
                description="a",
                quantity=Decimal(2),
                unit_price=Decimal("50.00"),
                amount=Decimal("100.00"),
            ),
            LineItem(
                description="b",
                quantity=Decimal(1),
                unit_price=Decimal("50.00"),
                amount=Decimal("50.00"),
            ),
        ],
    )
    return base.model_copy(update=changes)


def codes(issues: list[Issue]) -> set[tuple[str, str | None]]:
    return {(i.code, i.field) for i in issues}


def test_good_invoice_passes_every_rule() -> None:
    issues = validate(good_invoice(), CTX)
    assert issues == []
    assert decide(issues).status == "approved"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"invoice_number": None}, ("missing_field", "invoice_number")),
        ({"invoice_date": None}, ("missing_field", "invoice_date")),
        ({"currency": None}, ("missing_field", "currency")),
        ({"total": None}, ("missing_field", "total")),
        ({"vendor": Party(name=None)}, ("missing_field", "vendor.name")),
        ({"total": Decimal("181.00")}, ("total_mismatch", "total")),
        ({"subtotal": Decimal("140.00"), "tax_amount": Decimal("28.00"), "total": Decimal("168.00")},
         ("line_sum_mismatch", "subtotal")),
        ({"tax_amount": Decimal("25.00"), "total": Decimal("175.00")},
         ("tax_rate_mismatch", "tax_amount")),
        ({"vendor": Party(name="X", vat_id="FR41303265045")}, ("invalid_vat", "vendor.vat_id")),
        ({"vendor": Party(name="X", vat_id="GB980780685")}, ("invalid_vat", "vendor.vat_id")),
        ({"vendor": Party(name="X", iban="FR1420041010050500013M02607")},
         ("invalid_iban", "vendor.iban")),
        ({"invoice_date": date(2026, 6, 20)}, ("date_in_future", "invoice_date")),
        ({"invoice_date": date(2025, 1, 1), "due_date": None}, ("date_too_old", "invoice_date")),
        ({"due_date": date(2026, 5, 1)}, ("due_before_issue", "due_date")),
        ({"due_date": date(2027, 6, 1)}, ("due_far", "due_date")),
        ({"currency": "EURO"}, ("unknown_currency", "currency")),
    ],
)  # fmt: skip
def test_each_rule_catches_its_defect(
    changes: dict[str, object], expected: tuple[str, str | None]
) -> None:
    issues = validate(good_invoice(**changes), CTX)
    assert expected in codes(issues)
    assert decide(issues).status == "needs_review"


def test_line_amount_mismatch() -> None:
    lines = good_invoice().line_items
    lines[0] = lines[0].model_copy(update={"unit_price": Decimal("49.00")})
    issues = validate(good_invoice(line_items=lines), CTX)
    assert ("line_amount_mismatch", "line_items.0.amount") in codes(issues)


def test_rounding_within_two_cents_is_tolerated() -> None:
    issues = validate(good_invoice(total=Decimal("180.01")), CTX)
    assert issues == []


def test_credit_note_is_a_warning() -> None:
    inv = good_invoice(subtotal=None, tax_amount=None, line_items=[], total=Decimal("-50.00"))
    issues = validate(inv, CTX)
    assert codes(issues) == {("non_positive_total", "total"), ("total_unverified", "total")}
    assert decide(issues).status == "needs_review"


def test_duplicate_uses_the_lookup() -> None:
    seen = {("Durand SAS", "FAC-00042")}
    ctx = RuleContext(today=TODAY, is_duplicate=lambda v, n: (v, n) in seen)
    assert ("duplicate", "invoice_number") in codes(validate(good_invoice(), ctx))
    assert validate(good_invoice(invoice_number="FAC-00043"), ctx) == []


def test_total_without_anything_to_check_it_against_goes_to_review() -> None:
    inv = Invoice(
        invoice_number="1", invoice_date=date(2026, 6, 1), currency="EUR",
        vendor=Party(name="X"), total=Decimal(10),
    )  # fmt: skip
    assert codes(validate(inv, CTX)) == {("total_unverified", "total")}


def test_total_is_checked_without_tax_line() -> None:
    no_tax = good_invoice(tax_rate=None, tax_amount=None, total=Decimal("150.00"))
    assert validate(no_tax, CTX) == []
    wrong = good_invoice(tax_rate=None, tax_amount=None, total=Decimal("1500.00"))
    assert ("total_mismatch", "total") in codes(validate(wrong, CTX))


def test_total_is_checked_against_lines_without_subtotal() -> None:
    inv = good_invoice(subtotal=None, total=Decimal("180.00"))
    assert validate(inv, CTX) == []
    wrong = good_invoice(subtotal=None, total=Decimal("190.00"))
    assert ("total_mismatch", "total") in codes(validate(wrong, CTX))


@pytest.mark.parametrize("vat", ["CHE123456788TVA", "GB980780684", "FR40303265045"])
def test_non_eu_vat_numbers_are_checked_by_country(vat: str) -> None:
    assert validate(good_invoice(vendor=Party(name="X", vat_id=vat)), CTX) == []


def test_vat_from_country_without_checksum_is_only_noted() -> None:
    issues = validate(good_invoice(vendor=Party(name="X", vat_id="US123456789")), CTX)
    assert [(i.code, i.severity) for i in issues] == [("unverifiable_vat", "info")]
    assert decide(issues).status == "approved"


def test_info_issues_do_not_block_approval() -> None:
    info = Issue(code="note", field=None, severity="info", message="remarque")
    assert decide([info]).status == "approved"
