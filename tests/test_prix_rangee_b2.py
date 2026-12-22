"""Quantité ou prix unitaire mal lus sur une ligne dont la rangée imprime tout (mesure B2 du
18/12/2026) : doc-0043, prix d'une autre ligne ; doc-0039, quantité collée au prix
(« 2 879,13 € » lu 1 × 2 879,13 au lieu de 2 × 879,13)."""

from __future__ import annotations

from datetime import date

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import drop_unwritten_line_adjustments, unit_price_from_row
from invoice_ai.domain.models import Issue, RawInvoice, RawLineItem, RawParty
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


def repaired(invoice: RawInvoice) -> tuple[RawInvoice, list[Issue]]:
    """Même ordre que le pipeline : remises absentes de la page retirées, puis prix réparé."""
    cleaned, dropped = drop_unwritten_line_adjustments(invoice, document())
    fixed, issues = unit_price_from_row(cleaned, document())
    return fixed, [i for i in dropped + issues if i.code == "unit_price_from_row"]


def test_invented_discount_alone_blocks_the_repair() -> None:
    fixed, issues = unit_price_from_row(raw([WRONG_PRICE]), document())
    assert fixed.line_items[0].unit_price == "1 031,77 €" and issues == []


def mismatches(invoice: RawInvoice) -> int:
    found = validate(normalize(invoice).invoice, RuleContext(today=date(2026, 3, 9)))
    return sum(i.code == "line_amount_mismatch" for i in found)


def test_price_of_another_line_is_replaced_by_the_one_printed_on_the_row() -> None:
    fixed, issues = repaired(raw([WRONG_PRICE, GLUED]))
    assert fixed.line_items[0].unit_price == "309,52"
    assert fixed.line_items[0].quantity == "3"
    assert [i.code for i in issues] == ["unit_price_from_row"] * 2


def test_quantity_glued_to_the_price_is_split() -> None:
    fixed, _ = repaired(raw([WRONG_PRICE, GLUED]))
    assert (fixed.line_items[1].quantity, fixed.line_items[1].unit_price) == ("2", "879,13")
    assert mismatches(raw([WRONG_PRICE, GLUED])) == 2
    assert mismatches(fixed.model_copy(update={"line_items": [
        fixed.line_items[0].model_copy(update={"discount": None}), fixed.line_items[1]
    ]})) == 0  # fmt: skip


def test_swapped_line_amounts_are_never_repaired_into_a_wrong_approval() -> None:
    """Relecture neuve : montants de deux lignes lus à l'envers, la somme tient le sous-total.
    Chaque montant mène à la rangée de l'autre ligne, qui n'en porte pas la description."""
    page = "Désignation Qté PU Montant\nAlpha 2 50,00 € 100,00 €\nBeta 3 40,00 € 120,00 €\n"
    alpha = RawLineItem(description="Alpha", quantity="2", unit_price="50,00", amount="120,00")
    beta = RawLineItem(description="Beta", quantity="3", unit_price="40,00", amount="100,00")
    invoice = raw([alpha, beta], subtotal="220,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []
    assert mismatches(fixed) == 2


def test_two_lines_led_to_the_same_row_are_both_left_alone() -> None:
    page = "Désignation Qté PU Montant\nCâble réseau 2 50,00 € 100,00 €\n"
    one = RawLineItem(description="Câble réseau", quantity="1", unit_price="60,00", amount="100,00")
    two = RawLineItem(description="Câble réseau", quantity="4", unit_price="30,00", amount="100,00")
    invoice = raw([one, two], subtotal="200,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_line_with_a_discount_is_never_rewritten() -> None:
    """Relecture neuve : « 1 Alpha 2 50,00 € 50,00 € 50,00 € », remise réelle de 50,00 ; le
    n° de ligne 1 × 50,00 tombait sur le montant et la remise disparaissait ensuite."""
    page = "N° Désignation Qté PU Remise Montant\n1 Alpha 2 50,00 € 50,00 € 50,00 €\n"
    line = RawLineItem(description="Alpha", quantity="2", unit_price="50,00", discount="50,00",
                       amount="50,00 €")  # fmt: skip
    invoice = raw([line], subtotal="50,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_vat_rate_copied_as_discount_does_not_block_the_repair() -> None:
    """doc-0039 : « 2,1 % » de la colonne TVA recopié en remise, taux de la facture."""
    line = GLUED.model_copy(update={"discount": "2,1 %"})
    invoice = raw([line]).model_copy(update={"tax_rate": "2,1 %"})
    fixed, issues = unit_price_from_row(invoice, document())
    assert (fixed.line_items[0].quantity, fixed.line_items[0].unit_price) == ("2", "879,13")
    assert issues


def test_percent_discount_that_is_no_vat_rate_blocks_the_repair() -> None:
    line = GLUED.model_copy(update={"discount": "15 %"})
    invoice = raw([line]).model_copy(update={"tax_rate": "2,1 %"})
    fixed, issues = unit_price_from_row(invoice, document())
    assert fixed is invoice and issues == []


def test_vat_rate_is_never_taken_for_a_quantity() -> None:
    """« 20 % » × 5,00 = 100,00 : le taux n'est pas une quantité ; seul 4 × 25,00 reste."""
    page = "Article réseau 4 25,00 € 20 % 5,00 € 100,00 €\n"
    line = RawLineItem(description="Article réseau", quantity="1", unit_price="60,00",
                       amount="100,00 €")  # fmt: skip
    fixed, _ = unit_price_from_row(raw([line], subtotal="100,00 €"), document(page))
    assert (fixed.line_items[0].quantity, fixed.line_items[0].unit_price) == ("4", "25,00")


def test_without_a_subtotal_nothing_is_repaired() -> None:
    invoice = raw([WRONG_PRICE, GLUED], subtotal=None)
    fixed, issues = unit_price_from_row(invoice, document())
    assert fixed is invoice and issues == []


def test_two_couples_that_both_fit_leave_the_line_alone() -> None:
    """« 2 × 50,00 » et « 4 × 25,00 » tombent tous deux sur 100,00 : on ne choisit pas."""
    page = "Article réseau 2 50,00 € 4 25,00 € 100,00 €\nTotal HT 100,00 €\n"
    line = RawLineItem(description="Article réseau", quantity="1", unit_price="60,00",
                       amount="100,00 €")  # fmt: skip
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


# Sondes des relectures neuves de la PR #67, gelées : aucune ne doit être « réparée ».
HEADER = "Désignation Qté PU Montant\n"


def item(description: str, quantity: str, price: str, amount: str) -> RawLineItem:
    return RawLineItem(description=description, quantity=quantity, unit_price=price, amount=amount)


def test_swap_between_lines_sharing_a_word_is_left_for_review() -> None:
    page = HEADER + "Câble réseau 2 50,00 € 100,00 €\nCâble optique 3 40,00 € 120,00 €\n"
    invoice = raw([item("Câble réseau", "2", "50,00", "120,00"),
                   item("Câble optique", "3", "40,00", "100,00")], "220,00 €")  # fmt: skip
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == [] and mismatches(fixed) == 2


def test_swap_between_lines_with_the_same_description_is_left_for_review() -> None:
    page = HEADER + "Câble 2 50,00 € 100,00 €\nCâble 3 40,00 € 120,00 €\n"
    invoice = raw([item("Câble", "2", "50,00", "120,00"),
                   item("Câble", "3", "40,00", "100,00")], "220,00 €")  # fmt: skip
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_lines_with_the_same_description_are_told_apart_by_their_amount() -> None:
    """Essai B2 du 21/12/2026 : cinq PDF propres bloqués, tous avec deux ou trois lignes de même
    désignation (« Prestation de conseil » trois fois, doc-0094)."""
    page = HEADER + ("Écran 27 pouces 3 625,97 € 1 877,91 €\n"
                     "Prestation de conseil 1 542,07 € 542,07 €\n"
                     "Prestation de conseil 4 388,54 € 1 554,16 €\n"
                     "Prestation de conseil 4 628,38 € 2 513,52 €\n")  # fmt: skip
    invoice = raw([item("Écran 27 pouces", "1", "3 625,97 €", "1 877,91 €"),
                   item("Prestation de conseil", "1", "542,07 €", "542,07 €"),
                   item("Prestation de conseil", "1", "4 388,54 €", "1 554,16 €"),
                   item("Prestation de conseil", "4", "388,54 €", "2 513,52 €")],
                  "6 487,66 €")  # fmt: skip
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert [(x.quantity, (x.unit_price or "").rstrip(" €")) for x in fixed.line_items] == [
        ("3", "625,97"), ("1", "542,07"), ("4", "388,54"), ("4", "628,38"),
    ]  # fmt: skip
    assert len(issues) == 3 and mismatches(fixed) == 0


def test_same_description_and_same_amount_stay_for_review() -> None:
    page = HEADER + "Câble 2 50,00 € 100,00 €\nCâble 4 25,00 € 100,00 €\n"
    invoice = raw([item("Câble", "1", "2 50,00", "100,00"),
                   item("Câble", "1", "4 25,00", "100,00")], "200,00 €")  # fmt: skip
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_a_name_given_to_two_lines_blocks_the_repair_of_both() -> None:
    """Relecture de la PR 69 (lot, doc-0004) : « Eau minérale » lue « Travaux », et la vraie
    ligne Travaux en quantité collée. La réparer laisserait passer la désignation fausse."""
    page = HEADER + "Eau minérale 2 40,00 € 80,00 €\nTravaux 2 300,97 € 601,94 €\n"
    invoice = raw([item("Travaux", "2", "40,00", "80,00"),
                   item("Travaux", "1", "2 300,97", "601,94")], "681,94 €")  # fmt: skip
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == [] and mismatches(fixed) == 1


def test_a_line_printed_twice_with_other_numbers_is_left_for_review() -> None:
    page = HEADER + "Câble 2 50,00 € 100,00 €\nCâble 4 25,00 € 100,00 €\n"
    invoice = raw([item("Câble", "1", "50,00", "100,00")], "100,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_a_missing_quantity_or_price_is_taken_from_the_row() -> None:
    page = HEADER + "Câble 2 50,00 € 100,00 €\nÉcran 3 879,13 € 2 637,39 €\n"
    lines = [item("Câble", "2", "50,00", "100,00").model_copy(update={"unit_price": None}),
             item("Écran", "3", "3 879,13", "2 637,39").model_copy(update={"quantity": None})]  # fmt: skip
    fixed, _ = unit_price_from_row(raw(lines, "2 737,39 €"), document(page))
    assert [(x.quantity, x.unit_price) for x in fixed.line_items] == [
        ("2", "50,00"), ("3", "879,13"),
    ]  # fmt: skip


def test_a_glued_rate_between_quantity_and_price_does_not_block_the_repair() -> None:
    page = HEADER + "Câble 2 20% 879,13 € 1 758,26 €\n"
    fixed, _ = unit_price_from_row(raw([item("Câble", "1", "2 879,13", "1 758,26")], "1 758,26 €"),
                                   document(page))  # fmt: skip
    assert (fixed.line_items[0].quantity, fixed.line_items[0].unit_price) == ("2", "879,13")


def test_a_decimal_quantity_is_never_swapped_with_the_price() -> None:
    page = HEADER + "Conseil 12,50 25,00 € 312,50 €\n"
    invoice = raw([item("Conseil", "12,50", "30,00", "312,50")], "312,50 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_the_amount_itself_is_never_taken_for_the_price() -> None:
    """« 1 900,00 € » dont le modèle n'a lu que « 900,00 » : pas 1 × 900,00."""
    page = HEADER + "Pose 1 900,00 €\n"
    invoice = raw([item("Pose", "3", "900,00", "900,00")], "1 900,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_swap_among_three_lines_is_left_for_review() -> None:
    page = HEADER + ("Alpha 2 50,00 € 100,00 €\nBeta 3 40,00 € 120,00 €\n"
                     "Gamma 1 30,00 € 30,00 €\n")  # fmt: skip
    invoice = raw([item("Alpha", "2", "50,00", "120,00"), item("Beta", "3", "40,00", "100,00"),
                   item("Gamma", "1", "30,00", "30,00")], "250,00 €")  # fmt: skip
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_real_discount_equal_to_the_vat_rate_keeps_quantity_and_discount() -> None:
    """« 4 Alpha 5 20,00 € 20 % 80,00 € » : 5 × 20,00 − 20 % = 80,00, déjà juste ; le n° de
    ligne 4 × 20,00 = 80,00 ne doit pas remplacer la quantité ni effacer la remise."""
    page = "N° Désignation Qté PU Remise Montant\n4 Alpha 5 20,00 € 20 % 80,00 €\n"
    line = RawLineItem(description="Alpha", quantity="5", unit_price="20,00", discount="20 %",
                       amount="80,00 €")  # fmt: skip
    invoice = raw([line], "80,00 €").model_copy(update={"tax_rate": "20 %"})
    cleaned, _ = drop_unwritten_line_adjustments(invoice, document(page))
    fixed, issues = unit_price_from_row(cleaned, document(page))
    after, _ = drop_unwritten_line_adjustments(fixed, document(page))
    assert (after.line_items[0].quantity, after.line_items[0].discount) == ("5", "20 %")
    assert issues == []


def test_row_never_spans_two_pages() -> None:
    """Description en bas de page 1, chiffres en haut de page 2 au même n° de ligne OCR."""
    p1 = OcrPage(1, 600, 800, (OcrWord("Alpha", 0.99, BBox(10, 700, 30, 10), 5),))
    p2 = OcrPage(2, 600, 800, (OcrWord("5", 0.99, BBox(10, 10, 30, 10), 5),
                               OcrWord("20,00", 0.99, BBox(50, 10, 30, 10), 5),
                               OcrWord("100,00", 0.99, BBox(90, 10, 30, 10), 5)))  # fmt: skip
    invoice = raw([item("Alpha", "1", "70,00", "100,00")], "100,00 €")
    fixed, issues = unit_price_from_row(invoice, OcrDocument("x", "text", (p1, p2)))
    assert fixed is invoice and issues == []


# Mineurs de la troisième relecture, gelés.
def test_zero_amount_is_never_repaired() -> None:
    page = HEADER + "Câble offert 3 0,00 € 0,00 €\n"
    invoice = raw([item("Câble offert", "1", "5,00", "0,00")], "0,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_consistent_credit_note_line_is_left_alone() -> None:
    page = HEADER + "Retour câble 2 15,00 € -30,00 €\n"
    invoice = raw([item("Retour câble", "2", "-15,00", "-30,00")], "-30,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_printed_decimal_quantity_is_never_replaced_by_an_integer() -> None:
    page = HEADER + "Conseil 1,5 h 20,00 € 30,00 € dont 2 jours 15,00\n"
    invoice = raw([item("Conseil", "1", "20,00", "30,00")], "30,00 €")
    fixed, issues = unit_price_from_row(invoice, document(page))
    assert fixed is invoice and issues == []


def test_a_line_that_adds_up_with_a_quantity_not_on_its_row_goes_to_review() -> None:
    """1 × 140,18 tombe juste, mais la rangée imprime 2 × 70,09 : rien n'est réécrit, un humain
    regarde."""
    page = HEADER + "Clavier sans fil 2 70,09 € 140,18 €\nTotal HT 140,18 €\n"
    read = raw([item("Clavier sans fil", "1", "140,18 €", "140,18 €")], "140,18 €")
    fixed, issues = unit_price_from_row(read, document(page))
    assert fixed == read
    assert [(i.code, i.field) for i in issues] == [
        ("line_value_not_on_row", "line_items.0.quantity")
    ]


def test_a_net_price_not_on_the_row_of_a_gross_line_takes_the_printed_couple() -> None:
    """Lignes TTC : 2 × 250,00 + 20 % vaut bien 600,00, mais la rangée imprime 2 × 300,00."""
    page = HEADER + "Écran 27 pouces 2 300,00 € 600,00 €\nTotal HT 500,00 €\n"
    read = raw([item("Écran 27 pouces", "2", "250,00 €", "600,00 €")], "500,00 €")
    read = read.model_copy(update={"tax_rate": "20 %", "tax_amount": "100,00", "total": "600,00"})
    assert mismatches(read) == 0  # la règle des lignes accepte la lecture
    fixed, issues = unit_price_from_row(read, document(page))
    assert (fixed.line_items[0].quantity, fixed.line_items[0].unit_price) == ("2", "300,00")
    assert [i.code for i in issues] == ["unit_price_from_row"]


def test_a_number_of_the_description_is_not_an_unread_value() -> None:
    """Quantité 1 sous-entendue : le « 6 » de la désignation ne la contredit pas."""
    page = HEADER + "Bordeaux carton de 6 125,00 € 125,00 €\nTotal HT 125,00 €\n"
    read = raw([item("Bordeaux carton de 6", "1", "125,00 €", "125,00 €")], "125,00 €")
    assert unit_price_from_row(read, document(page)) == (read, [])
