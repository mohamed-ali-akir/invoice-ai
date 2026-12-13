"""Défauts trouvés par la relecture neuve n° 7 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

from invoice_ai.domain.decision import decide
from invoice_ai.domain.grounding import locate, nearest_label, reverse_charge_text_issues
from invoice_ai.domain.models import Party, VatLine
from invoice_ai.domain.rules import validate
from invoice_ai.einvoice import read_einvoice
from invoice_ai.export import ExportSettings, csv_text, exportable
from tests.einvoice_samples import DEFAULT, cii_xml
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import VALID, booked, plain
from tests.test_relecture_a2_6 import page

# 1. Solde après un acompte de 100 % ------------------------------------------------------------


def test_final_invoice_after_a_full_deposit_settles_the_deposit() -> None:
    deposit = booked(plain(document_type="prepayment"))
    final = booked(plain(prepaid=Decimal(1200), amount_due=Decimal(0), refers_to="AC-1"))
    total = {k: deposit.get(k, Decimal(0)) + final.get(k, Decimal(0)) for k in deposit | final}
    assert total["409100"] == Decimal(0)
    assert total["401000"] == Decimal(-1200)


# 2. « Facture N° … du 03/06/2026 » -------------------------------------------------------------


def test_date_after_the_invoice_number_on_the_same_line() -> None:
    assert nearest_label("Facture N° FA-2026-015 du") == "invoice_date"
    assert nearest_label("Facture émise le") == "invoice_date"
    assert nearest_label("Facture N°") == "invoice_number"


# 3. Étiquette collée à la valeur ---------------------------------------------------------------


def test_value_glued_to_its_label_is_grounded() -> None:
    words = page("N°FA-2026-015\nDate:03/06/2026").words
    assert locate("FA-2026-015", words)[0] == 1.0
    assert locate("03/06/2026", words)[0] == 1.0
    assert locate("FA-2026-016", words)[0] < 1.0


# 4. Mention d'autoliquidation oubliée par le modèle --------------------------------------------


def test_reverse_charge_written_on_the_page_but_not_read_is_flagged() -> None:
    text = "Dupont BTP\nFACTURE\nAutoliquidation - article 283-2 nonies du CGI\nTotal HT 10 000,00"
    issues = reverse_charge_text_issues(None, page(text))
    assert [(i.code, i.field, i.severity) for i in issues] == [
        ("reverse_charge_unread", "reverse_charge", "warning")
    ]
    assert reverse_charge_text_issues(True, page(text)) == []
    plain_page = page("Dupont SARL\nN° TVA intracommunautaire : FR40303265045\nTVA 20 %")
    assert reverse_charge_text_issues(None, plain_page) == []


# 5. Prestataire hors UE sans TVA ---------------------------------------------------------------


def test_non_eu_supplier_without_vat_is_reverse_charge() -> None:
    for vat in ("GB980780684", "CHE123456788TVA"):
        vendor = Party(name="Consulting Ltd", vat_id=vat)
        inv = plain(
            vendor=vendor,
            subtotal=Decimal(2000),
            tax_rate=None,
            tax_amount=None,
            total=Decimal(2000),
        )
        issues = validate(inv, CTX)
        assert ("reverse_charge", None) in codes(issues), vat
        assert decide(issues).status == "needs_review"


# 6. Note PMT qui cite l'article avant le montant -----------------------------------------------


def test_recovery_fee_is_the_amount_in_euros_not_the_article() -> None:
    note = (
        "<ram:IncludedNote><ram:Content>Indemnité forfaitaire (art. D. 441-5 C. com.) : 40 €"
        "</ram:Content><ram:SubjectCode>PMT</ram:SubjectCode></ram:IncludedNote>"
    )
    xml = cii_xml(DEFAULT).replace(
        b"</ram:IssueDateTime>", b"</ram:IssueDateTime>" + note.encode(), 1
    )
    assert read_einvoice(xml).invoice.recovery_fee == Decimal(40)


# 7. CSV : mêmes refus que le FEC, HT et TVA tirés de la ventilation ----------------------------


def test_csv_export_rejects_what_the_fec_rejects() -> None:
    usd = plain(currency="USD")
    kept, rejected = exportable([(1, plain()), (2, usd)], ExportSettings(), VALID)
    assert [doc_id for doc_id, _ in kept] == [1]
    assert len(rejected) == 1 and "USD" in rejected[0]


def test_csv_fills_amounts_from_the_vat_breakdown() -> None:
    inv = plain(
        subtotal=None,
        tax_rate=None,
        tax_amount=None,
        total=Decimal(1211),
        vat_breakdown=[
            VatLine(base=Decimal(1000), rate=Decimal(20), amount=Decimal(200)),
            VatLine(base=Decimal(10), rate=Decimal(10), amount=Decimal(1)),
        ],
    )
    text = csv_text([(1, inv)], ("ht", "tva", "ttc"))
    assert text.splitlines()[1] == "1010,00;201,00;1211,00"
