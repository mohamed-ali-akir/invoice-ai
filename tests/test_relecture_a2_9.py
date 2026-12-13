"""Défauts trouvés par la relecture neuve n° 9 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from invoice_ai.cli import main
from invoice_ai.domain.decision import decide
from invoice_ai.domain.models import LineItem, VatLine
from invoice_ai.domain.rules import validate
from tests.test_export import approved_store
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import booked, plain

BLOCKING = ("total_mismatch", "line_sum_mismatch", "tax_rate_mismatch", "vat_breakdown_mismatch")


def blocking(issues: list) -> list:  # type: ignore[type-arg]
    return [(i.code, i.field) for i in issues if i.code in BLOCKING]


# 1. Acompte déduit en ligne et aussi lu comme acompte ------------------------------------------


def test_deposit_line_with_prepaid_read_goes_to_review() -> None:
    lines = [
        LineItem(description="Travaux", amount=Decimal(1000)),
        LineItem(description="Acompte facture AC-1", amount=Decimal(-300)),
    ]
    inv = plain(
        line_items=lines,
        subtotal=Decimal(700),
        tax_amount=Decimal(140),
        total=Decimal(840),
        refers_to="AC-1",
        prepaid=Decimal(300),
    )
    issues = validate(inv, CTX)
    assert ("deposit_deducted_in_lines", "line_items.1.amount") in codes(issues)
    assert decide(issues).status == "needs_review"


def test_prepaid_without_amount_due_goes_to_review() -> None:
    issues = validate(plain(prepaid=Decimal(300)), CTX)
    assert ("prepaid_unverified", "prepaid") in codes(issues)
    complete = plain(prepaid=Decimal(300), amount_due=Decimal(900))
    assert ("prepaid_unverified", "prepaid") not in codes(validate(complete, CTX))


# 2 et 6. Tableau de TVA qui comprend le port ou les débours ------------------------------------


def test_vat_table_including_late_shipping_is_accepted() -> None:
    inv = plain(
        line_items=[LineItem(description="Article", amount=Decimal(100))],
        subtotal=Decimal(100),
        charges=Decimal(10),
        tax_amount=Decimal(22),
        total=Decimal(132),
        vat_breakdown=[VatLine(base=Decimal(110), rate=Decimal(20), amount=Decimal(22))],
    )
    assert blocking(validate(inv, CTX)) == []


def test_vat_table_listing_disbursements_at_zero_is_accepted() -> None:
    inv = plain(
        disbursements=Decimal(50),
        total=Decimal(1250),
        vat_breakdown=[
            VatLine(base=Decimal(1000), rate=Decimal(20), amount=Decimal(200)),
            VatLine(base=Decimal(50), rate=Decimal(0), amount=Decimal(0)),
        ],
    )
    assert blocking(validate(inv, CTX)) == []


# 3. Remise après le sous-total HT --------------------------------------------------------------


def test_discount_after_the_subtotal_is_accepted_and_booked() -> None:
    inv = plain(
        line_items=[LineItem(description="Article", amount=Decimal(1000))],
        subtotal=Decimal(1000),
        discount=Decimal(50),
        tax_amount=Decimal(190),
        total=Decimal(1140),
        vat_breakdown=[VatLine(base=Decimal(950), rate=Decimal(20), amount=Decimal(190))],
    )
    assert blocking(validate(inv, CTX)) == []
    accounts = booked(inv)
    assert accounts["607000"] == Decimal(950)
    assert accounts["445660"] == Decimal(190)


# 4. Ticket sans Total HT ni Total TVA ----------------------------------------------------------


def test_receipt_without_subtotal_is_checked_on_the_vat_table() -> None:
    table = [
        VatLine(base=Decimal(100), rate=Decimal(10), amount=Decimal(10)),
        VatLine(base=Decimal(200), rate=Decimal("10.5"), amount=Decimal(21)),
    ]
    common = {"subtotal": None, "tax_rate": None, "tax_amount": None, "total": Decimal(331)}
    without_lines = plain(vat_breakdown=table, **common)
    found = codes(validate(without_lines, CTX))
    assert ("total_unverified", "total") not in found
    assert ("total_mismatch", "total") not in found
    lines = [LineItem(description="a", amount=Decimal(110)), LineItem(amount=Decimal(221))]
    with_lines = plain(vat_breakdown=table, line_items=lines, **common)
    assert ("total_mismatch", "total") not in codes(validate(with_lines, CTX))
    wrong = plain(vat_breakdown=table, **(common | {"total": Decimal(350)}))
    assert ("total_mismatch", "total") in codes(validate(wrong, CTX))


# 5. Un export CSV ne retire pas les factures du FEC --------------------------------------------


def test_csv_export_does_not_consume_the_fec(tmp_path: Path) -> None:
    approved_store(tmp_path)
    data = ["--data", str(tmp_path)]
    csv_out, fec_out = tmp_path / "c.csv", tmp_path / "f.txt"
    assert main(["export", "csv", "--out", str(csv_out), *data]) == 0
    assert main(["export", "fec", "--out", str(fec_out), *data]) == 0
    assert "F-1" in fec_out.read_text(encoding="utf-8")
    second_csv = tmp_path / "c2.csv"
    assert main(["export", "csv", "--out", str(second_csv), *data]) == 0
    assert len(second_csv.read_text(encoding="utf-8").splitlines()) == 1
