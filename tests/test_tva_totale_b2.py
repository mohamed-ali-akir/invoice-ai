"""TVA totale prise sur la première ligne d'une ventilation à plusieurs taux (mesure B2 du
18/12/2026, doc-0086) : la ventilation est juste, la TVA totale lue est celle du taux à 20 %."""

from __future__ import annotations

from datetime import date

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import tax_total_from_breakdown
from invoice_ai.domain.models import RawInvoice, RawParty, RawVatLine
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import RuleContext, validate

PAGE = """Taux Base HT TVA due
20 % 4 673,40 € 934,68 €
2,1 % 16 753,65 € 351,83 €
21 427,05 €Total HT
1 286,51 €Montant TVA
22 713,56 €Total TTC
"""


def document(text: str = PAGE) -> OcrDocument:
    words = []
    for y, line in enumerate(text.splitlines()):
        for x, token in enumerate(line.split()):
            words.append(OcrWord(token, 0.99, BBox(10 + 40 * x, 10 + 12 * y, 38, 10), y))
    return OcrDocument("x", "text", (OcrPage(1, 600, 800, tuple(words)),))


def raw(tax: str = "934,68 €", total: str = "22 713,56 €") -> RawInvoice:
    return RawInvoice(
        language="fr",
        invoice_number="F202600598",
        invoice_date="28.02.2026",
        currency="EUR",
        vendor=RawParty(name="Poirier SA"),
        customer=RawParty(name="Client SAS"),
        subtotal="21 427,05 €",
        tax_amount=tax,
        total=total,
        vat_breakdown=[
            RawVatLine(base="4 673,40 €", rate="20 %", amount="934,68 €"),
            RawVatLine(base="16 753,65 €", rate="2,1 %", amount="351,83 €"),
        ],
    )


def codes(invoice: RawInvoice) -> set[str]:
    return {
        i.code for i in validate(normalize(invoice).invoice, RuleContext(today=date(2026, 3, 9)))
    }


def test_tax_of_one_rate_read_as_total_is_replaced_by_the_printed_sum() -> None:
    assert {"total_mismatch", "vat_breakdown_mismatch"} <= codes(raw())
    fixed, issues = tax_total_from_breakdown(raw(), document())
    assert fixed.tax_amount == "1 286,51"
    assert [(i.code, i.severity) for i in issues] == [("tax_total_from_breakdown", "info")]
    assert not {"total_mismatch", "vat_breakdown_mismatch"} & codes(fixed)


def test_sum_not_printed_on_the_page_changes_nothing() -> None:
    page = PAGE.replace("1 286,51 €Montant TVA\n", "")
    fixed, issues = tax_total_from_breakdown(raw(), document(page))
    assert fixed.tax_amount == "934,68 €" and issues == []


def test_total_that_does_not_match_the_sum_changes_nothing() -> None:
    """HT + somme des taux ≠ TTC : la ventilation elle-même est douteuse, on ne choisit pas."""
    fixed, issues = tax_total_from_breakdown(raw(total="22 361,73 €"), document())
    assert fixed.tax_amount == "934,68 €" and issues == []


def test_bases_that_do_not_add_up_to_the_subtotal_change_nothing() -> None:
    wrong_base = raw().model_copy(
        update={
            "vat_breakdown": [
                RawVatLine(base="4 000,00 €", rate="20 %", amount="934,68 €"),
                RawVatLine(base="16 753,65 €", rate="2,1 %", amount="351,83 €"),
            ]
        }
    )
    fixed, issues = tax_total_from_breakdown(wrong_base, document())
    assert fixed is wrong_base and issues == []


def test_a_date_is_never_taken_for_the_printed_sum() -> None:
    """Somme de TVA de 28,02 € : la date « 28.02.2026 » de la page n'en est pas l'impression."""
    small = raw(tax="20,00 €", total="128,02 €").model_copy(
        update={
            "subtotal": "100,00 €",
            "vat_breakdown": [
                RawVatLine(base="100,00 €", rate="20 %", amount="20,00 €"),
                RawVatLine(base="0,00 €", rate="2,1 %", amount="8,02 €"),
            ],
        }
    )
    fixed, issues = tax_total_from_breakdown(small, document("Date 28.02.2026\n"))
    assert fixed is small and issues == []


def test_read_total_that_is_no_rate_of_the_breakdown_changes_nothing() -> None:
    fixed, issues = tax_total_from_breakdown(raw(tax="999,99 €"), document())
    assert fixed.tax_amount == "999,99 €" and issues == []


def test_single_rate_invoice_is_never_touched() -> None:
    one = raw().model_copy(update={"vat_breakdown": raw().vat_breakdown[:1]})
    fixed, issues = tax_total_from_breakdown(one, document())
    assert fixed is one and issues == []


def test_right_total_is_left_alone() -> None:
    right = raw(tax="1 286,51 €")
    fixed, issues = tax_total_from_breakdown(right, document())
    assert fixed is right and issues == []
