"""Défauts trouvés par la relecture neuve n° 3 (lot A2), figés avant correction."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_ai.cli import main
from invoice_ai.domain.decision import decide
from invoice_ai.domain.models import Party, RawInvoice, VatLine
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import validate
from invoice_ai.domain.structured import document_type_issues
from invoice_ai.einvoice import read_einvoice
from invoice_ai.export import (
    ExportError,
    ExportSettings,
    auxiliary_account,
    fec_text,
    purchase_entries,
)
from invoice_ai.storage.db import Store
from tests.einvoice_samples import Sample, cii_xml
from tests.test_export import invoice
from tests.test_modele_francais import CTX, codes, french
from tests.test_storage import save_invoice, upload

VALID = date(2026, 6, 15)

# 1. Codes de type français oubliés ------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("262", "credit_note"),
        ("502", "credit_note"),
        ("503", "prepayment_credit"),
        ("500", "prepayment"),
    ],
)
def test_french_type_codes_are_known(code: str, expected: str) -> None:
    assert read_einvoice(cii_xml(Sample(type_code=code))).invoice.document_type == expected


def test_unknown_type_code_is_not_silently_an_invoice() -> None:
    inv = read_einvoice(cii_xml(Sample(type_code="325"))).invoice  # facture pro forma
    assert inv.document_type is None
    issues = document_type_issues("325")
    assert ("unknown_document_type", None) in codes(issues)
    assert decide(issues).status == "needs_review"
    assert document_type_issues("380") == []


# 2. Facture approuvée qui bloque tout l'export ------------------------------------------------


def test_invoice_without_vat_line_is_exported_with_zero_vat() -> None:
    franchise = french(tax_amount=None, tax_rate=None, total=Decimal(300), vat_breakdown=[])
    entries = purchase_entries(1, franchise, ExportSettings(), 1, VALID)
    assert {e.account: e.debit - e.credit for e in entries} == {
        "607000": Decimal(300),
        "401000": Decimal(-300),
    }


def test_invoice_without_subtotal_uses_total_minus_vat() -> None:
    inv = french(subtotal=None)
    entries = purchase_entries(1, inv, ExportSettings(), 1, VALID)
    assert sum(e.debit for e in entries) == sum(e.credit for e in entries)
    assert {e.account: e.debit for e in entries}["607000"] == Decimal(300)


def test_one_unexportable_invoice_does_not_block_the_batch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = Store(tmp_path / "invoice-ai.sqlite3")
    good = upload(tmp_path, store, b"a", "a.pdf")
    save_invoice(store, good, invoice(), "approved")
    bad = upload(tmp_path, store, b"b", "b.pdf")
    save_invoice(store, bad, invoice("UK-9", currency="GBP"), "approved")
    out = tmp_path / "lot.txt"
    assert main(["export", "fec", "--out", str(out), "--data", str(tmp_path)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "F-1" in text and "UK-9" not in text
    assert [doc for doc, _ in store.exportable(again=False)] == [bad]
    assert "UK-9" in capsys.readouterr().err


# 3. Autoliquidation -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        RawInvoice(tax_rate="Autoliquidation", reverse_charge=None),
        RawInvoice(reverse_charge="Autoliquidation - art. 283-2 nonies du CGI"),
        RawInvoice(reverse_charge="Reverse charge"),
    ],
)
def test_reverse_charge_is_read_from_text(raw: RawInvoice) -> None:
    assert normalize(raw).invoice.reverse_charge is True


def test_reverse_charge_goes_to_review_and_is_not_booked_without_vat() -> None:
    inv = french(reverse_charge=True, tax_amount=Decimal(0), total=Decimal(300), vat_breakdown=[])
    issues = validate(inv, CTX)
    assert ("reverse_charge", None) in codes(issues)
    assert decide(issues).status == "needs_review"
    with pytest.raises(ExportError, match="autoliquidation"):
        purchase_entries(1, inv, ExportSettings(), 1, VALID)


def test_xml_reverse_charge_category_is_read() -> None:
    xml = cii_xml(Sample(rate=Decimal("0"))).replace(
        b"<ram:CategoryCode>S</ram:CategoryCode>", b"<ram:CategoryCode>AE</ram:CategoryCode>"
    )
    assert read_einvoice(xml).invoice.reverse_charge is True
    assert read_einvoice(cii_xml(Sample())).invoice.reverse_charge is None


# 4. Deux fournisseurs sur un même compte auxiliaire --------------------------------------------


def test_distinct_suppliers_never_share_an_auxiliary_account() -> None:
    settings = ExportSettings()
    names = [
        "Etablissements Martin Frères",
        "Etablissements Martinez",
        "Transports Martin et Fils",
        "Transports Martin SA",
    ]
    accounts = [auxiliary_account(settings, Party(name=n)) for n in names]
    assert len(set(accounts)) == len(names)
    assert all(len(a) <= 17 for a in accounts)
    assert auxiliary_account(settings, Party(name="Durand SAS")) == "FDURANDSAS"
    assert auxiliary_account(settings, Party(name="SARL Électricité Générale")).startswith(
        "FSARLELECTRI"
    )


def test_siren_does_not_split_a_supplier_account() -> None:
    party = Party(name="Etablissements Martin Frères", siren="303265045")
    same = Party(name="Etablissements Martin Frères")
    assert auxiliary_account(ExportSettings(), party) == auxiliary_account(ExportSettings(), same)


def test_same_reduced_name_is_one_supplier_in_a_batch() -> None:
    a = invoice("F-1", vendor="Durand SAS")
    b = invoice("F-2", vendor="DURAND S.A.S.")  # même clé, autre graphie : même fournisseur
    fec_text([(1, a), (2, b)], ExportSettings(), 1, VALID)  # accepté : même nom réduit


# 5. Ventilation sans ligne « Total TVA » -------------------------------------------------------


def test_breakdown_stands_in_for_a_missing_vat_total() -> None:
    inv = french(tax_amount=None)
    assert ("total_mismatch", "total") not in codes(validate(inv, CTX))


# 6. Taux recopié sur une facture à deux taux ---------------------------------------------------


def test_single_rate_is_not_checked_against_a_multi_rate_invoice() -> None:
    inv = french(tax_rate=Decimal(20))
    assert ("tax_rate_mismatch", "tax_amount") not in codes(validate(inv, CTX))
    single = french(
        tax_rate=Decimal(20),
        tax_amount=Decimal(50),
        vat_breakdown=[VatLine(base=Decimal(300), rate=Decimal(20), amount=Decimal(60))],
    )
    assert ("tax_rate_mismatch", "tax_amount") in codes(validate(single, CTX))
