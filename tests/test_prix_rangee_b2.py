"""Quantité ou prix unitaire mal lus sur une ligne dont la rangée imprime tout (mesure B2 du
18/12/2026) : doc-0043, prix d'une autre ligne ; doc-0039, quantité collée au prix
(« 2 879,13 € » lu 1 × 2 879,13 au lieu de 2 × 879,13)."""

from __future__ import annotations

from datetime import date

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import unit_price_from_row
from invoice_ai.domain.models import RawInvoice, RawLineItem, RawParty
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import RuleContext, validate

PAGE = """Désignation Qté PU HT TVA Montant HT
Câbles réseau RJ45 3 m 3 309,52 € 20 % 928,56 €
Abonnement presse professionnelle 2 879,13 € 2,1 % 1 758,26 €
Total HT 2 686,82 €
"""


def document(text: str = PAGE) -> OcrDocument:
    words = []
    for y, line in enumerate(text.splitlines()):
        for x, token in enumerate(line.split()):
            words.append(OcrWord(token, 0.99, BBox(10 + 40 * x, 10 + 12 * y, 38, 10), y))
    return OcrDocument("x", "text", (OcrPage(1, 600, 800, tuple(words)),))


def raw(lines: list[RawLineItem], subtotal: str | None = "2 686,82 €") -> RawInvoice:
    return RawInvoice(
        language="fr",
        invoice_number="F1",
        invoice_date="01/03/2026",
        currency="EUR",
        vendor=RawParty(name="Pelletier SAS"),
        customer=RawParty(name="Client SAS"),
        line_items=lines,
        subtotal=subtotal,
    )


WRONG_PRICE = RawLineItem(description="Câbles réseau RJ45 3 m", quantity="3",
                          unit_price="1 031,77 €", discount="619,06", amount="928,56 €")  # fmt: skip
GLUED = RawLineItem(description="Abonnement presse professionnelle", quantity="1",
                    unit_price="2 879,13 €", amount="1 758,26 €")  # fmt: skip


def mismatches(invoice: RawInvoice) -> int:
    found = validate(normalize(invoice).invoice, RuleContext(today=date(2026, 3, 9)))
    return sum(i.code == "line_amount_mismatch" for i in found)


def test_price_of_another_line_is_replaced_by_the_one_printed_on_the_row() -> None:
    fixed, issues = unit_price_from_row(raw([WRONG_PRICE, GLUED]), document())
    assert fixed.line_items[0].unit_price == "309,52"
    assert fixed.line_items[0].quantity == "3"
    assert [i.code for i in issues] == ["unit_price_from_row"] * 2


def test_quantity_glued_to_the_price_is_split() -> None:
    fixed, _ = unit_price_from_row(raw([WRONG_PRICE, GLUED]), document())
    assert (fixed.line_items[1].quantity, fixed.line_items[1].unit_price) == ("2", "879,13")
    assert mismatches(raw([WRONG_PRICE, GLUED])) == 2
    assert mismatches(fixed.model_copy(update={"line_items": [
        fixed.line_items[0].model_copy(update={"discount": None}), fixed.line_items[1]
    ]})) == 0  # fmt: skip


def test_without_a_subtotal_nothing_is_repaired() -> None:
    invoice = raw([WRONG_PRICE, GLUED], subtotal=None)
    fixed, issues = unit_price_from_row(invoice, document())
    assert fixed is invoice and issues == []


def test_two_couples_that_both_fit_leave_the_line_alone() -> None:
    """« 2 × 50,00 » et « 4 × 25,00 » tombent tous deux sur 100,00 : on ne choisit pas."""
    page = "Article 2 50,00 € 4 25,00 € 100,00 €\nTotal HT 100,00 €\n"
    line = RawLineItem(description="Article", quantity="1", unit_price="60,00", amount="100,00 €")
    invoice = raw([line], subtotal="100,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_line_that_is_already_right_is_untouched() -> None:
    right = RawLineItem(description="Câbles réseau RJ45 3 m", quantity="3", unit_price="309,52 €",
                        amount="928,56 €")  # fmt: skip
    invoice = raw([right])
    fixed, issues = unit_price_from_row(invoice, document())
    assert fixed is invoice and issues == []


def test_amount_missing_from_the_page_changes_nothing() -> None:
    line = RawLineItem(description="Câbles", quantity="3", unit_price="1 031,77", amount="999,99")
    invoice = raw([line])
    fixed, issues = unit_price_from_row(invoice, document())
    assert fixed is invoice and issues == []
