"""Défauts trouvés par la relecture neuve n° 5 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

from invoice_ai.domain.decision import decide
from invoice_ai.domain.grounding import GROUNDED_FIELDS, raw_fields
from invoice_ai.domain.models import LineItem, Party, RawInvoice, RawLineItem
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import validate
from invoice_ai.einvoice import read_einvoice
from invoice_ai.export import CSV_COLUMNS, ExportError, ExportSettings, csv_text, purchase_entries
from tests.einvoice_samples import Sample, cii_xml
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import VALID, plain

# 1. Fournisseur UE sans aucune ligne de TVA ----------------------------------------------------


def test_eu_supplier_with_no_vat_read_is_reverse_charge() -> None:
    vendor = Party(name="Acme Ltd", vat_id="IE6388047V")
    inv = plain(
        vendor=vendor,
        subtotal=Decimal(490),
        tax_rate=None,
        tax_amount=None,
        total=Decimal(490),
    )
    issues = validate(inv, CTX)
    assert ("reverse_charge", None) in codes(issues)
    assert decide(issues).status == "needs_review"
    try:
        purchase_entries(1, inv, ExportSettings(), 1, VALID)
    except ExportError as exc:
        assert "autoliquidation" in str(exc)
    else:
        raise AssertionError("export attendu en échec")


# 2. Les débours et la retenue de garantie sont ancrés ------------------------------------------


def test_disbursements_and_retention_are_grounded() -> None:
    assert {"disbursements", "retention"} <= set(GROUNDED_FIELDS)
    fields = raw_fields(RawInvoice(disbursements="80,00", retention="60,00"))
    assert fields["disbursements"] == "80,00"
    assert fields["retention"] == "60,00"


# 3. CSV d'une facture de solde -----------------------------------------------------------------


def test_csv_shows_deposit_and_amount_due() -> None:
    assert {"acompte", "retenue", "net_a_payer"} <= set(CSV_COLUMNS)
    inv = plain(prepaid=Decimal(360), amount_due=Decimal(840))
    text = csv_text([(1, inv)], ("ttc", "acompte", "net_a_payer"))
    assert text.splitlines()[1] == "1200,00;360,00;840,00"


# 4. Frais de ligne (éco-participation) en XML --------------------------------------------------


def test_xml_line_charge_is_part_of_the_line_check() -> None:
    xml = cii_xml(Sample()).replace(
        b"<ram:SpecifiedTradeSettlementLineMonetarySummation>",
        b"<ram:SpecifiedTradeAllowanceCharge><ram:ChargeIndicator><udt:Indicator>true"
        b"</udt:Indicator></ram:ChargeIndicator><ram:ActualAmount>10.00</ram:ActualAmount>"
        b"</ram:SpecifiedTradeAllowanceCharge>"
        b"<ram:SpecifiedTradeSettlementLineMonetarySummation>",
        1,
    )
    (line,) = read_einvoice(xml).invoice.line_items
    assert line.charge == Decimal("10.00")
    with_charge = line.model_copy(update={"amount": line.amount + Decimal(10)})
    inv = plain(line_items=[with_charge], subtotal=with_charge.amount)
    inv = inv.model_copy(update={"tax_amount": None, "total": None})
    assert ("line_amount_mismatch", "line_items.0.amount") not in codes(validate(inv, CTX))


# 5. Débours dans le tableau des lignes ---------------------------------------------------------


def test_disbursements_listed_as_a_line_do_not_break_the_line_sum() -> None:
    lines = [
        LineItem(description="Honoraires", amount=Decimal(1000)),
        LineItem(description="Frais de greffe (débours)", amount=Decimal(45)),
    ]
    inv = plain(line_items=lines, disbursements=Decimal(45), total=Decimal(1245))
    assert ("line_sum_mismatch", "subtotal") not in codes(validate(inv, CTX))


# 6. Remise globale en pourcentage --------------------------------------------------------------


def test_global_discount_in_percent_is_read_on_the_lines() -> None:
    raw = RawInvoice(
        line_items=[RawLineItem(amount="600,00"), RawLineItem(amount="400,00")],
        discount="Remise 5 %",
        subtotal="950,00",
    )
    result = normalize(raw)
    assert result.invoice.discount == Decimal("50.00")
    assert not [i for i in result.issues if i.field == "discount"]


# 7. Retenue de garantie ------------------------------------------------------------------------


def test_retention_is_part_of_the_amount_due_and_stays_owed() -> None:
    inv = plain(retention=Decimal(60), amount_due=Decimal(1140))
    assert ("amount_due_mismatch", "amount_due") not in codes(validate(inv, CTX))
    entries = purchase_entries(1, inv, ExportSettings(), 1, VALID)
    assert not [e for e in entries if e.account.startswith("409")]
    supplier = sum(e.credit - e.debit for e in entries if e.account.startswith("401"))
    assert supplier == Decimal(1200)


# 8. Le README décrit le modèle français --------------------------------------------------------


def test_readme_describes_the_french_model() -> None:
    from pathlib import Path

    readme = Path(__file__).resolve().parents[1].joinpath("README.md").read_text(encoding="utf-8")
    assert "un seul taux de TVA par facture" not in readme
    assert "pas encore d'exemple officiel public" not in readme
    for word in ("acompte", "SIREN", "débours", "retenue de garantie", "test_modele_francais"):
        assert word in readme, word
