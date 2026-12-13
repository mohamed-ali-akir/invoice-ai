import dataclasses
from datetime import date, timedelta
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
        vendor=Party(
            name="Durand SAS",
            vat_id="FR40303265045",
            iban="FR1420041010050500013M02606",
            siren="303265045",
            siret="30326504500011",
            rcs="RCS Lyon 303 265 045",
        ),
        customer=Party(name="Client SA", siren="404833048"),
        late_penalty="taux BCE majoré de 10 points",
        early_payment_discount="pas d'escompte pour paiement anticipé",
        recovery_fee=Decimal(40),
        operation_category="services",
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
    assert codes(issues) == {
        ("non_positive_total", "total"),
        ("total_unverified", "total"),
        ("tax_amount_missing", "tax_amount"),
    }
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
    assert codes(validate(inv, CTX)) == {
        ("total_unverified", "total"),
        ("reverse_charge_possible", "reverse_charge"),  # ni identifiant français ni TVA
    }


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
    vendor = good_invoice().vendor.model_copy(update={"name": "X", "vat_id": vat})
    issues = validate(good_invoice(vendor=vendor), CTX)
    # Un fournisseur étranger qui facture de la TVA reçoit en plus la remarque « TVA étrangère ».
    assert [i for i in issues if i.code != "foreign_vat"] == []


def test_vat_from_country_without_checksum_is_only_noted() -> None:
    issues = validate(good_invoice(vendor=Party(name="X", vat_id="US123456789")), CTX)
    assert [(i.code, i.severity) for i in issues] == [
        ("unverifiable_vat", "info"),
        ("foreign_vat", "info"),
    ]
    assert decide(issues).status == "approved"


def test_info_issues_do_not_block_approval() -> None:
    info = Issue(code="note", field=None, severity="info", message="remarque")
    assert decide([info]).status == "approved"


LEGIT_IBAN = "FR1420041010050500013M02606"


def codes_with(ctx: RuleContext, inv: Invoice | None = None) -> set[str]:
    return {i.code for i in validate(inv or good_invoice(), ctx)}


def test_first_iban_of_a_supplier_goes_to_review() -> None:
    ctx = RuleContext(today=TODAY, known_ibans=lambda inv: None)
    issues = validate(good_invoice(), ctx)
    assert "new_vendor_iban" in {i.code for i in issues}
    assert decide(issues).status == "needs_review"


def test_changed_iban_is_an_error() -> None:
    ctx = RuleContext(
        today=TODAY, known_ibans=lambda inv: frozenset({"FR7630006000011234567890189"})
    )
    changed = [i for i in validate(good_invoice(), ctx) if i.code == "iban_changed"]
    assert changed and changed[0].severity == "error" and changed[0].field == "vendor.iban"


def test_known_iban_passes_whatever_the_spacing() -> None:
    ctx = RuleContext(today=TODAY, known_ibans=lambda inv: frozenset({LEGIT_IBAN}))
    spaced = good_invoice(vendor=Party(name="Durand SAS", iban="FR14 2004 1010 0505 0001 3M02 606"))
    assert not codes_with(ctx, spaced) & {"new_vendor_iban", "iban_changed"}


def test_same_amount_same_supplier_other_number_is_flagged() -> None:
    ctx = RuleContext(
        today=TODAY, similar_invoice=lambda inv: "FAC-00041 du 2026-05-28 (document 7)"
    )
    issues = [i for i in validate(good_invoice(), ctx) if i.code == "possible_duplicate"]
    assert issues and issues[0].severity == "warning" and "FAC-00041" in issues[0].message
    assert "possible_duplicate" not in codes_with(
        RuleContext(today=TODAY, similar_invoice=lambda inv: None)
    )


def test_large_amount_is_never_approved_alone() -> None:
    ctx = RuleContext(today=TODAY, auto_approve_max=Decimal("150.00"))
    big = [i for i in validate(good_invoice(), ctx) if i.code == "amount_over_threshold"]
    assert big and big[0].severity == "warning"
    small = RuleContext(today=TODAY, auto_approve_max=Decimal("1000"))
    assert "amount_over_threshold" not in codes_with(small)


def test_french_vendor_with_a_non_legal_vat_rate_is_flagged() -> None:
    odd = good_invoice(tax_rate=Decimal(19), tax_amount=Decimal("28.50"), total=Decimal("178.50"))
    assert "unusual_vat_rate" in codes_with(CTX, odd)
    assert "unusual_vat_rate" not in codes_with(CTX)
    foreign = good_invoice(
        tax_rate=Decimal(19),
        tax_amount=Decimal("28.50"),
        total=Decimal("178.50"),
        vendor=Party(name="Müller GmbH", vat_id="DE136695976"),
    )
    assert "unusual_vat_rate" not in codes_with(CTX, foreign)


# --- Bornes exactes, champs et messages ------------------------------------------------------


def issues_of(inv: Invoice, ctx: RuleContext = CTX) -> list[Issue]:
    return validate(inv, ctx)


@pytest.mark.parametrize(
    "rate", ["0", "20", "10", "5.5", "2.1", "8.5", "1.75", "1.05", "13", "0.9"]
)
def test_every_legal_french_rate_is_accepted(rate: str) -> None:
    subtotal = Decimal("1000.00")
    tax = (subtotal * Decimal(rate) / 100).quantize(Decimal("0.01"))
    inv = good_invoice(
        tax_rate=Decimal(rate),
        tax_amount=tax,
        subtotal=subtotal,
        total=subtotal + tax,
        line_items=[],
    )
    assert issues_of(inv) == []


def test_illegal_rate_is_caught_even_with_a_lowercase_spaced_vat_number() -> None:
    inv = good_invoice(
        vendor=Party(name="Durand SAS", vat_id="fr 40303265045"),
        tax_rate=Decimal(19),
        tax_amount=Decimal("28.50"),
        total=Decimal("178.50"),
    )
    found = [i for i in issues_of(inv) if i.code == "unusual_vat_rate"]
    assert [(i.field, i.severity) for i in found] == [("tax_rate", "warning")]
    assert found[0].message == "taux de 19 % : ce n'est pas un taux de TVA français"


def test_total_mismatch_message_names_its_source() -> None:
    (issue,) = [i for i in issues_of(good_invoice(total=Decimal("181.00"))) if i.field == "total"]
    assert issue.message == "HT 150.00 + TVA 30.00 = 180.00, mais le total lu est 181.00"
    no_tax = good_invoice(tax_amount=None, tax_rate=None, total=Decimal("151.00"))
    (issue,) = [i for i in issues_of(no_tax) if i.code == "total_mismatch"]
    assert issue.message == "HT 150.00 (pas de TVA lue) = 150.00, mais le total lu est 151.00"
    from_lines = good_invoice(subtotal=None, total=Decimal("181.00"))
    (issue,) = [i for i in issues_of(from_lines) if i.code == "total_mismatch"]
    assert issue.message == (
        "somme des lignes 150.00 + TVA 30.00 = 180.00, mais le total lu est 181.00"
    )
    nothing = good_invoice(subtotal=None, line_items=[])
    (issue,) = [i for i in issues_of(nothing) if i.code == "total_unverified"]
    assert (issue.field, issue.severity) == ("total", "warning")
    assert issue.message == "ni total HT ni lignes complètes : le total ne peut pas être recoupé"


def test_incomplete_line_is_not_checked_and_bad_line_is_described() -> None:
    lines = [
        LineItem(description="a", quantity=None, unit_price=Decimal(1), amount=Decimal(99)),
        LineItem(description="b", quantity=Decimal(2), unit_price=None, amount=Decimal(98)),
        LineItem(description="c", quantity=Decimal(2), unit_price=Decimal(1), amount=None),
    ]
    inv = good_invoice(line_items=lines)
    assert not [i for i in issues_of(inv) if i.code == "line_amount_mismatch"]
    wrong = good_invoice(
        line_items=[
            LineItem(
                description="a",
                quantity=Decimal(2),
                unit_price=Decimal("50.00"),
                amount=Decimal(90),
            ),
            LineItem(
                description="b",
                quantity=Decimal(1),
                unit_price=Decimal("60.00"),
                amount=Decimal(60),
            ),
        ]
    )
    (issue,) = [i for i in issues_of(wrong) if i.code == "line_amount_mismatch"]
    assert issue.field == "line_items.0.amount"
    assert issue.message == "ligne 1 : 2 × 50.00 = 100.00, montant lu 90"


def test_tax_is_rounded_to_the_cent_before_comparison() -> None:
    inv = good_invoice(
        subtotal=Decimal("10.03"),
        tax_rate=Decimal("5.5"),
        tax_amount=Decimal("0.55"),
        total=Decimal("10.58"),
        line_items=[],
    )
    assert issues_of(inv) == []


@pytest.mark.parametrize(("days", "too_old"), [(365, False), (366, True)])
def test_an_invoice_is_too_old_after_exactly_one_year(days: int, too_old: bool) -> None:
    issued = TODAY - timedelta(days=days)
    inv = good_invoice(invoice_date=issued, due_date=issued)
    assert (("date_too_old", "invoice_date") in codes(issues_of(inv))) is too_old


@pytest.mark.parametrize(("days", "future"), [(1, False), (2, True)])
def test_one_day_ahead_is_tolerated_for_time_zones(days: int, future: bool) -> None:
    issued = TODAY + timedelta(days=days)
    found = ("date_in_future", "invoice_date") in codes(
        issues_of(good_invoice(invoice_date=issued, due_date=issued))
    )
    assert found is future


@pytest.mark.parametrize(("days", "far"), [(180, False), (181, True)])
def test_due_date_is_far_beyond_180_days(days: int, far: bool) -> None:
    inv = good_invoice(due_date=date(2026, 6, 1) + timedelta(days=days))
    assert (("due_far", "due_date") in codes(issues_of(inv))) is far


@pytest.mark.parametrize(("total", "flagged"), [("0", True), ("0.01", False)])
def test_zero_total_is_flagged(total: str, flagged: bool) -> None:
    inv = good_invoice(
        total=Decimal(total), subtotal=Decimal(total), tax_amount=Decimal(0), line_items=[]
    )
    inv = inv.model_copy(update={"tax_rate": Decimal(0)})
    assert (("non_positive_total", "total") in codes(issues_of(inv))) is flagged


def test_same_party_needs_two_equal_names() -> None:
    nameless = good_invoice(vendor=Party(), customer=Party())
    assert ("same_party", "vendor.name") not in codes(issues_of(nameless))
    same = good_invoice(customer=Party(name="durand  s.a.s"))
    (issue,) = [i for i in issues_of(same) if i.code == "same_party"]
    assert (issue.field, issue.severity) == ("vendor.name", "error")


def test_threshold_and_vat_issues_point_at_their_field() -> None:
    ctx = RuleContext(today=TODAY, auto_approve_max=Decimal(100))
    (issue,) = [i for i in issues_of(good_invoice(), ctx) if i.code == "amount_over_threshold"]
    assert issue.field == "total"
    us = good_invoice(vendor=Party(name="Acme", vat_id="US123456789"))
    (issue,) = [i for i in issues_of(us) if i.code == "unverifiable_vat"]
    assert (issue.field, issue.severity) == ("vendor.vat_id", "info")


def test_iban_issues_name_the_vendor_or_a_default() -> None:
    ctx = RuleContext(today=TODAY, known_ibans=lambda inv: set())
    (issue,) = [i for i in issues_of(good_invoice(), ctx) if i.code == "new_vendor_iban"]
    assert issue.field == "vendor.iban"
    assert issue.message == (
        "premier IBAN connu pour Durand SAS : "
        "le confirmer par un autre canal avant le premier paiement"
    )
    anonymous = good_invoice(vendor=Party(iban="FR1420041010050500013M02606"))
    messages = [i.message for i in issues_of(anonymous, ctx) if i.code == "new_vendor_iban"]
    assert messages[0].startswith("premier IBAN connu pour ce fournisseur : ")
    other = RuleContext(today=TODAY, known_ibans=lambda inv: {"FR76B", "FR76A"})
    (issue,) = [i for i in issues_of(good_invoice(), other) if i.code == "iban_changed"]
    assert (issue.field, issue.severity) == ("vendor.iban", "error")
    assert issue.message == (
        "IBAN différent de ceux déjà payés à Durand SAS (FR76A, FR76B) : "
        "appeler le fournisseur au numéro habituel"
    )
    (issue,) = [i for i in issues_of(anonymous, other) if i.code == "iban_changed"]
    assert "payés à ce fournisseur (" in issue.message


def test_near_duplicate_points_at_the_total() -> None:
    ctx = RuleContext(today=TODAY, similar_invoice=lambda inv: "FAC-00041 du 2026-05-30")
    (issue,) = [i for i in issues_of(good_invoice(), ctx) if i.code == "possible_duplicate"]
    assert (issue.field, issue.severity) == ("total", "warning")


def test_rule_context_cannot_be_changed() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        CTX.max_age_days = 1  # type: ignore[misc]
