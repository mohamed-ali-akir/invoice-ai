"""Défauts trouvés par la relecture neuve n° 20 (lot A2), figés avant correction."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_ai.domain.models import Invoice, LineItem, Party
from invoice_ai.domain.normalize import compact_id
from invoice_ai.domain.rules import has_foreign_vat, validate
from invoice_ai.export import CSV_COLUMNS, csv_text
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import plain
from tests.test_storage import make_store, new_doc, save_invoice

# 1. N° de TVA recopié avec son étiquette -------------------------------------------------------


@pytest.mark.parametrize(
    "copied",
    [
        "Numéro de TVA intracommunautaire : FR40303265045",
        "Numéro de TVA FR40303265045",
        "Num. TVA : FR40303265045",
        "N° d'identification à la TVA : FR40303265045",
    ],
)
def test_vat_number_copied_with_its_label(copied: str) -> None:
    assert compact_id(copied) == "FR40303265045"


def test_unknown_prefix_is_not_foreign_vat() -> None:
    inv = plain(vendor=Party(name="Dupont", vat_id="NUMRODETVAFR40303265045"))
    assert not has_foreign_vat(inv)
    german = plain(vendor=Party(name="Müller GmbH", vat_id="DE136695976"))
    assert has_foreign_vat(german)


# 2. Facture rectificative déjà réglée ----------------------------------------------------------


def test_corrective_invoice_already_paid_goes_to_review() -> None:
    inv = plain(refers_to="FA-2026-0042", prepaid=Decimal(1200), amount_due=Decimal(0))
    assert ("invoice_with_reference", "refers_to") in codes(validate(inv, CTX))


def test_balance_invoice_with_its_deposit_stays_quiet() -> None:
    inv = plain(refers_to="FA-2026-0042", prepaid=Decimal(360), amount_due=Decimal(840))
    assert ("invoice_with_reference", "refers_to") not in codes(validate(inv, CTX))


# 3. Facture mensuelle au même montant ----------------------------------------------------------


def test_monthly_invoice_is_not_a_duplicate(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    first = new_doc(store, tmp_path, "a")
    may = Invoice(
        invoice_number="LOY-2026-05",
        invoice_date=date(2026, 5, 1),
        vendor=Party(name="SCI Les Tilleuls"),
        total=Decimal("1500.00"),
    )
    save_invoice(store, first, may, "approved")
    second = new_doc(store, tmp_path, "b")
    june = may.model_copy(
        update={"invoice_number": "LOY-2026-06", "invoice_date": date(2026, 6, 1)}
    )
    assert store.similar_invoice(second, june) is None
    early = may.model_copy(
        update={"invoice_number": "LOY-2026-06", "invoice_date": date(2026, 5, 28)}
    )
    assert store.similar_invoice(second, early) is None


# 4. « Payable d'avance » -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "description",
    [
        "Loyer du 3e trimestre 2026, payable d'avance",
        "Abonnement logiciel annuel, facturé d'avance",
    ],
)
def test_paid_in_advance_is_not_a_deposit(description: str) -> None:
    inv = plain(line_items=[LineItem(description=description, amount=Decimal(1000))])
    assert ("deposit_invoice_probable", "document_type") not in codes(validate(inv, CTX))


# 5. Débours dans le CSV ------------------------------------------------------------------------


def test_csv_shows_disbursements() -> None:
    inv = plain(disbursements=Decimal(50), amount_due=Decimal(1250))
    assert "debours" in CSV_COLUMNS
    text = csv_text([(1, inv)], ("ttc", "debours"))
    # TTC du CSV = dette fournisseur (401), débours compris, comme le FEC (relecture 22).
    assert text.splitlines()[1] == "1250,00;50,00"
