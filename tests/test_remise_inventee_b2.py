"""Remise de ligne inventée par le modèle (mesure B2 du 18/12/2026) : sur une facture propre,
le modèle range la TVA de chaque ligne en remise, valeur écrite nulle part ; la ligne ne tombe
plus juste et la facture part en révision pour `line_amount_mismatch`."""

from __future__ import annotations

from datetime import date

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import drop_unwritten_line_adjustments
from invoice_ai.domain.models import RawInvoice, RawLineItem, RawParty
from invoice_ai.domain.normalize import normalize
from invoice_ai.domain.rules import RuleContext, validate

PAGE = """Pelletier SAS
Facture n° : 2026/00289 Date de facture : 11/03/2026
Description Quantité Prix unitaire HT Remise Taux Total HT ligne
Hébergement serveur mensuel 3 407,31 € 20 % 1 221,93 €
Formation utilisateurs (1 jour) 5 111,15 € 20 % 555,75 €
Câbles réseau RJ45 3 m 12 123,10 € 10 % 20 % 1 329,48 €
Montant HT 3 107,16 €
"""


def document(text: str = PAGE) -> OcrDocument:
    words = []
    for y, line in enumerate(text.splitlines()):
        for x, token in enumerate(line.split()):
            words.append(OcrWord(token, 0.99, BBox(10 + 40 * x, 10 + 12 * y, 38, 10), y))
    return OcrDocument("x", "text", (OcrPage(1, 600, 800, tuple(words)),))


def raw(lines: list[RawLineItem]) -> RawInvoice:
    return RawInvoice(
        invoice_number="2026/00289",
        invoice_date="11/03/2026",
        currency="EUR",
        vendor=RawParty(name="Pelletier SAS"),
        customer=RawParty(name="Meyer Industrie SAS"),
        line_items=lines,
        subtotal="3 107,16",
        total="3 728,59",
        tax_amount="621,43",
    )


INVENTED = [
    RawLineItem(description="Hébergement serveur mensuel", quantity="3", unit_price="407,31",
                discount="244,39", amount="1 221,93"),
    RawLineItem(description="Formation utilisateurs (1 jour)", quantity="5", unit_price="111,15",
                discount="111,15", amount="555,75"),
]  # fmt: skip


def test_line_discount_written_nowhere_is_dropped_and_said() -> None:
    cleaned, issues = drop_unwritten_line_adjustments(raw(INVENTED), document())
    assert [line.discount for line in cleaned.line_items] == [None, None]
    assert [i.code for i in issues] == ["line_adjustment_unused"] * 2
    assert {i.severity for i in issues} == {"info"}
    assert issues[0].field == "line_items.0.discount"


def test_without_the_invented_discount_the_line_check_passes() -> None:
    ctx = RuleContext(today=date(2026, 4, 1))
    before = validate(normalize(raw(INVENTED)).invoice, ctx)
    assert "line_amount_mismatch" in {i.code for i in before}
    cleaned, _ = drop_unwritten_line_adjustments(raw(INVENTED), document())
    after = validate(normalize(cleaned).invoice, ctx)
    assert "line_amount_mismatch" not in {i.code for i in after}


def test_discount_printed_on_the_page_is_kept() -> None:
    real = RawLineItem(description="Câbles réseau RJ45 3 m", quantity="12", unit_price="123,10",
                       discount="10 %", amount="1 329,48")  # fmt: skip
    cleaned, issues = drop_unwritten_line_adjustments(raw([real]), document())
    assert cleaned.line_items[0].discount == "10 %"
    assert issues == []


def test_dropping_never_hides_a_wrong_line_amount() -> None:
    """Remise réelle mais mal lue : retirée, la ligne ne tombe pas juste et part en révision."""
    misread = RawLineItem(description="Câbles réseau RJ45 3 m", quantity="12", unit_price="123,10",
                          discount="11 %", amount="1 329,48")  # fmt: skip
    cleaned, issues = drop_unwritten_line_adjustments(raw([misread]), document())
    assert cleaned.line_items[0].discount is None and issues
    found = validate(normalize(cleaned).invoice, RuleContext(today=date(2026, 4, 1)))
    assert "line_amount_mismatch" in {i.code for i in found}


def test_vat_rate_copied_as_discount_is_dropped_when_the_line_is_right_without_it() -> None:
    """Mesure du 18/12/2026, doc-0001 : « 20 % » de la colonne Taux recopié en remise ; il figure
    bien dans la rangée, mais 3 × 407,31 = 1 221,93 sans remise."""
    line = RawLineItem(description="Hébergement serveur mensuel", quantity="3",
                       unit_price="407,31 €", discount="20 %", amount="1 221,93 €")  # fmt: skip
    cleaned, issues = drop_unwritten_line_adjustments(raw([line]), document())
    assert cleaned.line_items[0].discount is None
    assert [i.code for i in issues] == ["line_adjustment_unused"]
    found = validate(normalize(cleaned).invoice, RuleContext(today=date(2026, 4, 1)))
    assert "line_amount_mismatch" not in {i.code for i in found}


def test_without_a_printed_subtotal_the_line_arithmetic_alone_never_drops_a_discount() -> None:
    """Vraie remise de 20 % et montant brut recopié au lieu du net : sans sous-total, aucune
    somme ne recouperait la ligne ; la remise reste et la ligne part en révision."""
    line = RawLineItem(description="Hébergement serveur mensuel", quantity="3",
                       unit_price="407,31 €", discount="20 %", amount="1 221,93 €")  # fmt: skip
    invoice = raw([line]).model_copy(update={"subtotal": None})
    cleaned, issues = drop_unwritten_line_adjustments(invoice, document())
    assert cleaned.line_items[0].discount == "20 %"
    assert issues == []
    found = validate(normalize(cleaned).invoice, RuleContext(today=date(2026, 4, 1)))
    assert "line_amount_mismatch" in {i.code for i in found}


def test_discount_written_with_another_sign_or_spacing_is_kept() -> None:
    for written in ("-10 %", "10%", "−10%"):
        line = RawLineItem(description="Câbles réseau RJ45 3 m", quantity="12",
                           unit_price="123,10", discount=written, amount="1 329,48")  # fmt: skip
        cleaned, issues = drop_unwritten_line_adjustments(raw([line]), document())
        assert cleaned.line_items[0].discount == written, written
        assert issues == [], written


def test_zero_discount_is_dropped_without_noise() -> None:
    line = RawLineItem(description="Hébergement serveur mensuel", quantity="3",
                       unit_price="407,31", discount="0,00", amount="1 221,93")  # fmt: skip
    cleaned, issues = drop_unwritten_line_adjustments(raw([line]), document())
    assert cleaned.line_items[0].discount is None
    assert issues == []


def test_line_without_amount_keeps_its_discount_for_the_line_check() -> None:
    line = RawLineItem(description="Hébergement serveur mensuel", quantity="3",
                       unit_price="407,31", discount="244,39")  # fmt: skip
    cleaned, issues = drop_unwritten_line_adjustments(raw([line]), document())
    assert cleaned.line_items[0].discount == "244,39"
    assert issues == []


def test_charge_written_nowhere_is_dropped_too() -> None:
    line = RawLineItem(description="Formation utilisateurs (1 jour)", quantity="5",
                       unit_price="111,15", charge="12,00", amount="555,75")  # fmt: skip
    cleaned, issues = drop_unwritten_line_adjustments(raw([line]), document())
    assert cleaned.line_items[0].charge is None
    assert issues[0].field == "line_items.0.charge"
