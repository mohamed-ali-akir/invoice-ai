"""Export comptable (GRILLE.md, A3) : CSV paramétrable et fichier des écritures comptables (FEC,
article A47 A-1 du LPF)."""

from __future__ import annotations

import random
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_ai.cli import main
from invoice_ai.domain.models import Invoice, Party
from invoice_ai.export import (
    CSV_COLUMNS,
    FEC_COLUMNS,
    ExportError,
    ExportSettings,
    csv_text,
    fec_text,
    purchase_entries,
)
from invoice_ai.storage.db import Store
from tests.test_storage import upload

FEC_HEADER = (
    "JournalCode|JournalLib|EcritureNum|EcritureDate|CompteNum|CompteLib|CompAuxNum|CompAuxLib|"
    "PieceRef|PieceDate|EcritureLib|Debit|Credit|EcritureLet|DateLet|ValidDate|Montantdevise|"
    "Idevise"
)
VALID = date(2026, 12, 11)


def invoice(
    number: str = "F-1",
    subtotal: str = "100.00",
    rate: str = "20",
    tax: str = "20.00",
    total: str = "120.00",
    vendor: str = "Durand SAS",
    currency: str = "EUR",
) -> Invoice:
    return Invoice(
        invoice_number=number,
        invoice_date=date(2026, 6, 1),
        due_date=date(2026, 7, 1),
        currency=currency,
        vendor=Party(name=vendor, vat_id="FR40303265045", iban="FR1420041010050500013M02606"),
        subtotal=Decimal(subtotal),
        tax_rate=Decimal(rate),
        tax_amount=Decimal(tax),
        total=Decimal(total),
    )


def amount(text: str) -> Decimal:
    return Decimal(text.replace(",", ".")) if text else Decimal(0)


@pytest.mark.grille("A3", "csv_parametrable")
def test_csv_has_the_chosen_columns_separator_and_decimal_mark() -> None:
    rows = [(7, invoice())]
    text = csv_text(rows, columns=("numero", "fournisseur", "ttc", "date"), separator=";")
    lines = text.splitlines()
    assert lines == ["numero;fournisseur;ttc;date", "F-1;Durand SAS;120,00;2026-06-01"]
    dotted = csv_text(rows, columns=("id", "ht", "tva"), separator=",", decimal=".")
    assert dotted.splitlines() == ["id,ht,tva", "7,100.00,20.00"]
    assert set(CSV_COLUMNS) >= {"id", "numero", "date", "fournisseur", "ht", "tva", "ttc"}
    with pytest.raises(ExportError, match="colonne inconnue"):
        csv_text(rows, columns=("numero", "mot_de_passe"))
    with pytest.raises(ExportError, match="séparateur"):
        csv_text(rows, columns=("ttc",), separator=",", decimal=",")
    # Champ qui commence comme une formule de tableur : neutralisé.
    evil = csv_text([(1, invoice(vendor="=HYPERLINK(1)"))], columns=("fournisseur",))
    assert evil.splitlines()[1] == "'=HYPERLINK(1)"
    # Le séparateur et les retours à la ligne d'un champ ne cassent pas la ligne.
    odd = csv_text([(1, invoice(vendor="A;B\nC"))], columns=("fournisseur", "ttc"), separator=";")
    assert odd.splitlines()[1] == '"A;B C";120,00'


@pytest.mark.grille("A3", "ecritures_equilibrees")
def test_entries_balance_on_a_generated_batch() -> None:
    rng = random.Random(11)
    settings = ExportSettings()
    for n in range(300):
        subtotal = Decimal(rng.randint(1, 10_000_000)) / 100
        rate = Decimal(rng.choice(["20", "10", "5.5", "2.1", "0"]))
        tax = (subtotal * rate / 100).quantize(Decimal("0.01"))
        inv = invoice(f"F-{n}", str(subtotal), str(rate), str(tax), str(subtotal + tax))
        entries = purchase_entries(n, inv, settings, number=n + 1, valid_date=VALID)
        assert sum(e.debit for e in entries) == sum(e.credit for e in entries) == subtotal + tax
        accounts = [e.account for e in entries]
        assert accounts[0] == settings.expense_account
        assert accounts[-1] == settings.supplier_account
        assert (settings.vat_account in accounts) == (tax != 0)
    vat = next(
        e for e in purchase_entries(1, invoice(), settings, 1, VALID) if e.account == "445660"
    )
    assert vat.debit == Decimal("20.00") and vat.account_label == "TVA déductible 20 %"
    with pytest.raises(ExportError, match="déséquilibrée"):
        purchase_entries(1, invoice(total="121.00"), settings, 1, VALID)
    with pytest.raises(ExportError, match="montant manquant"):
        purchase_entries(1, Invoice(invoice_number="F-9", subtotal=Decimal(1)), settings, 1, VALID)
    with pytest.raises(ExportError, match="devise"):
        purchase_entries(1, invoice(currency="USD"), settings, 1, VALID)


@pytest.mark.grille("A3", "fec_colonnes")
def test_fec_has_the_18_columns_in_order() -> None:
    text = fec_text([(1, invoice())], ExportSettings(), first_number=1, valid_date=VALID)
    lines = text.splitlines()
    assert lines[0] == FEC_HEADER
    assert "|".join(FEC_COLUMNS) == FEC_HEADER
    assert len(lines) == 4  # charge, TVA, fournisseur
    for line in lines[1:]:
        cells = line.split("|")
        assert len(cells) == 18
        record = dict(zip(FEC_COLUMNS, cells, strict=True))
        assert record["JournalCode"] == "HA" and record["JournalLib"] == "Achats"
        assert record["EcritureNum"] == "1" and record["PieceRef"] == "F-1"
        assert record["EcritureLib"] == "Durand SAS F-1"
    supplier = dict(zip(FEC_COLUMNS, lines[3].split("|"), strict=True))
    assert supplier["CompteNum"] == "401000"
    assert supplier["CompAuxNum"] == "FDURANDSAS" and supplier["CompAuxLib"] == "Durand SAS"
    expense = dict(zip(FEC_COLUMNS, lines[1].split("|"), strict=True))
    assert expense["CompAuxNum"] == "" and expense["CompteNum"] == "607000"
    tab = fec_text([(1, invoice())], ExportSettings(separator="\t"), 1, VALID)
    assert tab.splitlines()[0] == FEC_HEADER.replace("|", "\t")
    with pytest.raises(ExportError, match="séparateur"):
        ExportSettings(separator=";")


@pytest.mark.grille("A3", "fec_dates_montants")
def test_fec_dates_and_amounts_line_by_line() -> None:
    rows = [(1, invoice()), (2, invoice("F-2", "1234.50", "20", "246.90", "1481.40"))]
    text = fec_text(rows, ExportSettings(), first_number=41, valid_date=VALID)
    for line in text.splitlines()[1:]:
        record = dict(zip(FEC_COLUMNS, line.split("|"), strict=True))
        for column in ("EcritureDate", "PieceDate", "ValidDate"):
            assert re.fullmatch(r"\d{8}", record[column]), (column, record[column])
        assert record["EcritureDate"] == record["PieceDate"] == "20260601"
        assert record["ValidDate"] == "20261211"
        for column in ("Debit", "Credit"):
            assert re.fullmatch(r"\d+,\d{2}", record[column]), (column, record[column])
        assert (amount(record["Debit"]) == 0) != (amount(record["Credit"]) == 0)
        assert record["Montantdevise"] == "" and record["Idevise"] == ""
        assert record["EcritureLet"] == "" and record["DateLet"] == ""
    second = [line.split("|") for line in text.splitlines()[1:] if "|42|" in line]
    assert [c[11] for c in second] == ["1234,50", "246,90", "0,00"]
    assert [c[12] for c in second] == ["0,00", "0,00", "1481,40"]
    # Un séparateur dans un libellé ne crée pas de colonne en trop.
    odd = fec_text([(1, invoice(vendor="A|B\tC"))], ExportSettings(), 1, VALID)
    assert all(len(line.split("|")) == 18 for line in odd.splitlines())


@pytest.mark.grille("A3", "avoir_sens_inverse")
def test_credit_note_entries_are_reversed() -> None:
    settings = ExportSettings()
    credit = invoice("AV-1", "-100.00", "20", "-20.00", "-120.00")
    entries = purchase_entries(1, credit, settings, 1, VALID)
    by_account = {e.account: e for e in entries}
    assert by_account["607000"].credit == Decimal("100.00") and by_account["607000"].debit == 0
    assert by_account["445660"].credit == Decimal("20.00")
    assert by_account["401000"].debit == Decimal("120.00") and by_account["401000"].credit == 0
    assert sum(e.debit for e in entries) == sum(e.credit for e in entries)
    lines = fec_text([(1, credit)], settings, 1, VALID).splitlines()[1:]
    assert [line.split("|")[11] for line in lines] == ["0,00", "0,00", "120,00"]


def approved_store(tmp_path: Path) -> tuple[Store, int, int]:
    from tests.test_storage import save_invoice

    store = Store(tmp_path / "invoice-ai.sqlite3")
    approved = upload(tmp_path, store, b"a", "a.pdf")
    save_invoice(store, approved, invoice(), "approved")
    pending = upload(tmp_path, store, b"b", "b.pdf")
    save_invoice(store, pending, invoice("F-2"), "needs_review")
    return store, approved, pending


@pytest.mark.grille("A3", "pas_double_export")
def test_an_invoice_is_never_exported_twice_unless_asked(tmp_path: Path) -> None:
    store, approved, _ = approved_store(tmp_path)
    data = ["--data", str(tmp_path)]
    first, second, third = (tmp_path / f"{n}.txt" for n in ("un", "deux", "trois"))
    assert main(["export", "fec", "--out", str(first), *data]) == 0
    assert "F-1" in first.read_text(encoding="utf-8")
    assert main(["export", "fec", "--out", str(second), *data]) == 0
    assert second.read_text(encoding="utf-8").splitlines() == [FEC_HEADER]
    assert main(["export", "fec", "--out", str(third), "--again", *data]) == 0
    assert "F-1" in third.read_text(encoding="utf-8")
    assert main(["export", "fec", "--out", str(third), *data]) == 1  # ne réécrit pas un fichier
    assert [e["action"] for e in store.events(approved)].count("exported") == 2
    assert store.exportable(again=False) == []
    # Les numéros d'écriture continuent d'un export à l'autre.
    numbers = {line.split("|")[2] for line in third.read_text(encoding="utf-8").splitlines()[1:]}
    assert numbers == {"2"}


@pytest.mark.grille("A3", "non_approuvee_jamais")
def test_an_unapproved_invoice_is_never_exported(tmp_path: Path) -> None:
    store, approved, pending = approved_store(tmp_path)
    assert [doc_id for doc_id, _ in store.exportable(again=True)] == [approved]
    out = tmp_path / "export.csv"
    columns = "id,numero,ttc"
    assert (
        main(["export", "csv", "--out", str(out), "--columns", columns, "--data", str(tmp_path)])
        == 0
    )
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines == ["id;numero;ttc", f"{approved};F-1;120,00"]
    assert "F-2" not in out.read_text(encoding="utf-8")
    assert "exported" not in [e["action"] for e in store.events(pending)]


REFERENCE = Path(__file__).parent / "data" / "export"


def reference_invoices() -> list[tuple[int, Invoice]]:
    """Une facture complète, un avoir, une facture sans taux ni échéance dont le nom de
    fournisseur ressemble à une formule de tableur et contient un séparateur et un saut de ligne."""
    bare = Invoice(
        invoice_number="F-3",
        invoice_date=date(2026, 6, 2),
        currency="EUR",
        vendor=Party(name='=Cmd "x";\nsuite'),
        subtotal=Decimal("10"),
        tax_rate=None,
        tax_amount=Decimal("0.55"),
        total=Decimal("10.55"),
    )
    credit = invoice(
        number="AV-2", subtotal="-50.00", tax="-10.00", total="-60.00", vendor="Martin et fils"
    )
    return [(1, invoice()), (2, credit), (3, bare)]


def test_fec_matches_the_reference_file_exactly() -> None:
    """Fichier relu à la main : libellés, comptes, sens des avoirs, dates, compte auxiliaire."""
    expected = (REFERENCE / "reference.fec.txt").read_text(encoding="utf-8")
    assert fec_text(reference_invoices(), ExportSettings(), 7, VALID) == expected


def test_csv_matches_the_reference_file_exactly() -> None:
    """Les montants d'un avoir restent des nombres (« -50,00 », pas « '-50,00 ») ; seul le texte
    qui commence comme une formule est neutralisé."""
    expected = (REFERENCE / "reference.csv").read_text(encoding="utf-8")
    assert csv_text(reference_invoices(), CSV_COLUMNS) == expected
    tricky = invoice(vendor="-2+3")
    assert ";'-2+3;" in csv_text([(1, tricky)], CSV_COLUMNS)
