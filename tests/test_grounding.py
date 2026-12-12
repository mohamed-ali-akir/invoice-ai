from __future__ import annotations

import dataclasses

import pytest

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import (
    GROUNDED_FIELDS,
    FieldEvidence,
    currency_issues,
    ground,
    grounding_issues,
    label_issues,
    locate,
    nearest_label,
    raw_fields,
)
from invoice_ai.domain.models import RawInvoice, RawParty


def words(text: str, conf: float = 0.95) -> list[OcrWord]:
    out = []
    for i, line in enumerate(text.splitlines()):
        for j, w in enumerate(line.split()):
            out.append(OcrWord(w, conf, BBox(j * 50, i * 20, 40, 12), i))
    return out


TEXT = "Durand SAS\nFACTURE\nN° de facture : FAC-00042\nDate : 04/03/2026\nTotal TTC 1 234,56 €"


def document(conf: float = 0.95) -> OcrDocument:
    return OcrDocument("x", "ocr", (OcrPage(1, 600, 800, tuple(words(TEXT, conf))),))


def test_exact_value_is_found_with_its_words() -> None:
    score, found = locate("FAC-00042", words(TEXT))
    assert score == 1.0
    assert [w.text for w in found] == ["FAC-00042"]


def test_multi_word_value_across_ocr_tokens() -> None:
    score, found = locate("1 234,56 €", words(TEXT))
    assert score == 1.0
    assert "1" in [w.text for w in found]


def test_invented_value_is_not_grounded() -> None:
    raw = RawInvoice(
        invoice_number="FAC-00043", total="1 234,56 €", vendor=RawParty(name="Durand SAS")
    )
    issues = grounding_issues(ground(raw, document()))
    assert [(i.code, i.field) for i in issues] == [("not_grounded", "invoice_number")]


def test_short_value_does_not_match_inside_a_longer_number() -> None:
    score, _ = locate("234", words("Total 1234,56"))
    assert score < 0.9


def test_low_ocr_confidence_is_flagged() -> None:
    raw = RawInvoice(invoice_number="FAC-00042")
    evidence = ground(raw, document(conf=0.4))
    assert evidence["invoice_number"].confidence < 0.5
    issues = grounding_issues(evidence)
    assert [(i.code, i.field) for i in issues] == [("low_ocr_confidence", "invoice_number")]


def test_grounded_values_raise_no_issue() -> None:
    raw = RawInvoice(
        invoice_number="FAC-00042",
        invoice_date="04/03/2026",
        total="1 234,56 €",
        vendor=RawParty(name="Durand SAS"),
    )
    assert grounding_issues(ground(raw, document())) == []


# --- Bornes, champs contrôlés, étiquettes et bloc client ----------------------------------


def page_words(lines: list[list[tuple[str, float]]]) -> list[OcrWord]:
    out = []
    for i, line in enumerate(lines):
        for j, (text, conf) in enumerate(line):
            out.append(OcrWord(text, conf, BBox(j * 100, i * 20, 90, 12), i))
    return out


def doc_of(text: str, conf: float = 0.95) -> OcrDocument:
    lines = [[(w, conf) for w in line.split()] for line in text.splitlines()]
    return OcrDocument("x", "ocr", (OcrPage(1, 800, 800, tuple(page_words(lines))),))


FULL = RawInvoice(
    invoice_number="FAC-1",
    invoice_date="01/02/2026",
    due_date="03/04/2026",
    vendor=RawParty(
        name="Durand",
        vat_id="FR40303265045",
        iban="FR7630006000011234567890189",
        siren="303265045",
        siret="30326504500011",
    ),
    subtotal="100,00",
    tax_amount="20,00",
    total="120,00",
    purchase_order="PO-77",
    customer=RawParty(name="Client SA", siren="404833048"),
    currency="EUR",
    refers_to="FAC-0",
    discount="5,00",
    prepaid="30,00",
    amount_due="90,00",
    recovery_fee="40",
    charges="12,00",
    disbursements="8,00",
    retention="6,00",
    document_type="Facture",
)
FULL_TEXT = (
    "Durand\nFAC-1\n01/02/2026\n03/04/2026\nFR40303265045\nFR7630006000011234567890189\n"
    "100,00\n20,00\n120,00\nPO-77\nClient SA\nEUR\n303265045\n30326504500011\n404833048\n"
    "FAC-0\n5,00\n30,00\n90,00\n40\n12,00\n8,00\n6,00\nFacture"
)


def test_every_controlled_field_is_grounded_and_nothing_else() -> None:
    evidence = ground(FULL, doc_of(FULL_TEXT))
    assert set(evidence) == set(GROUNDED_FIELDS)
    assert set(raw_fields(FULL)) == set(GROUNDED_FIELDS)
    assert {path: ev.value for path, ev in evidence.items()} == raw_fields(FULL)
    assert all(ev.match == 1.0 for ev in evidence.values())
    assert grounding_issues(evidence) == []


def test_every_controlled_field_is_flagged_when_absent() -> None:
    evidence = ground(FULL, doc_of("rien de tout cela\nsur cette page"))
    issues = grounding_issues(evidence)
    assert {i.field for i in issues} == set(GROUNDED_FIELDS)
    assert {(i.code, i.severity) for i in issues} == {("not_grounded", "warning")}


def test_fields_outside_the_list_are_never_flagged() -> None:
    ev = FieldEvidence("vendor.address", "1 rue X", 0.0, 0.1, ())
    assert grounding_issues({"vendor.address": ev}) == []


def test_not_grounded_message_gives_the_value_and_the_resemblance() -> None:
    ev = FieldEvidence("total", "120,00", 0.5, 0.95, ())
    (issue,) = grounding_issues({"total": ev})
    assert issue.message == (
        "« 120,00 » introuvable tel quel dans le document (ressemblance 50%) : "
        "valeur peut-être inventée ou mal lue"
    )


@pytest.mark.parametrize(("conf", "flagged"), [(0.74, True), (0.75, False), (0.76, False)])
def test_ocr_confidence_threshold_is_three_quarters(conf: float, flagged: bool) -> None:
    ev = FieldEvidence("total", "120,00", 1.0, conf, ())
    issues = grounding_issues({"total": ev})
    if flagged:
        (issue,) = issues
        assert (issue.code, issue.field, issue.severity) == (
            "low_ocr_confidence",
            "total",
            "warning",
        )
        assert issue.message == "lecture OCR incertaine de « 120,00 » (confiance 74%)"
    else:
        assert issues == []


@pytest.mark.parametrize(
    ("path", "match", "flagged"),
    [
        ("vendor.name", 0.9, False),
        ("vendor.name", 0.89, True),
        ("invoice_number", 0.99, True),
        ("invoice_number", 1.0, False),
    ],
)
def test_only_the_vendor_name_tolerates_a_small_difference(
    path: str, match: float, flagged: bool
) -> None:
    ev = FieldEvidence(path, "v", match, 0.95, ())
    assert bool(grounding_issues({path: ev})) is flagged


def test_one_letter_misread_in_a_ten_letter_name_is_tolerated() -> None:
    raw = RawInvoice(vendor=RawParty(name="Dupontelle"))
    evidence = ground(raw, doc_of("Dupontelie SARL"))
    assert evidence["vendor.name"].match == pytest.approx(0.9)
    assert grounding_issues(evidence) == []


def test_field_confidence_is_the_mean_of_its_words() -> None:
    lines = [[("Total", 0.9), ("1", 0.6), ("234,56", 1.0)]]
    doc = OcrDocument("x", "ocr", (OcrPage(1, 800, 800, tuple(page_words(lines))),))
    ev = ground(RawInvoice(total="1 234,56"), doc)["total"]
    assert ev.ocr_confidence == pytest.approx(0.8)
    assert ev.confidence == pytest.approx(0.8)
    assert dataclasses.is_dataclass(ev)
    with pytest.raises(dataclasses.FrozenInstanceError):
        ev.match = 0.0  # type: ignore[misc]


def test_value_split_in_more_ocr_words_than_it_has() -> None:
    """Une valeur d'un mot lue en trois morceaux (fenêtre de n + 2 mots)."""
    score, found = locate("123456", page_words([[("12", 1.0), ("34", 1.0), ("56", 1.0)]]))
    assert score == 1.0 and [w.text for w in found] == ["12", "34", "56"]


def test_value_glued_in_fewer_ocr_words_than_it_has() -> None:
    """Deux mots du LLM collés en un seul par l'OCR (fenêtre de n - 1 mots)."""
    score, found = locate("FAC 0042", page_words([[("x", 1.0), ("FAC0042", 1.0)]]))
    assert score == 1.0 and [w.text for w in found] == ["FAC0042"]


def test_empty_value_or_page_is_not_located() -> None:
    assert locate("", page_words([[("a", 1.0)]])) == (0.0, ())
    assert locate("a", []) == (0.0, ())
    assert locate(" .,", page_words([[("a", 1.0)]])) == (0.0, ())


def test_edge_punctuation_glued_by_the_ocr_is_ignored() -> None:
    for glued in ("FAC-1,", "(FAC-1)", "#FAC-1:", "[FAC-1];", "FAC-1."):
        assert locate("FAC-1", page_words([[(glued, 1.0)]]))[0] == 1.0, glued


def test_repeated_value_is_taken_after_its_own_label() -> None:
    """Total = sous-total (pas de TVA) : le total est celui qui suit « Total TTC »."""
    doc = doc_of("Sous-total 50,00\nTotal TTC 50,00")
    ev = ground(RawInvoice(total="50,00", subtotal="50,00"), doc)
    assert ev["total"].words[0].line == 1
    assert ev["subtotal"].words[0].line == 0
    assert label_issues(ev, doc) == []


@pytest.mark.parametrize(
    ("text", "field"),
    [
        ("Due date", "due_date"),
        ("Date d'échéance", "due_date"),
        ("Sous-total", "subtotal"),
        ("Total HT", "subtotal"),
        ("Total TTC", "total"),
        ("N° de facture", "invoice_number"),
        ("Bon de commande", "purchase_order"),
        ("TVA", "tax_amount"),
        ("Bonjour", None),
    ],
)
def test_nearest_label_prefers_the_latest_then_the_longest(text: str, field: str | None) -> None:
    assert nearest_label(text) == field


def test_swapped_fields_are_reported_with_both_names() -> None:
    doc = doc_of("Bon de commande FAC-1")
    ev = ground(RawInvoice(invoice_number="FAC-1"), doc)
    (issue,) = label_issues(ev, doc)
    assert (issue.code, issue.field, issue.severity) == (
        "label_mismatch",
        "invoice_number",
        "warning",
    )
    assert issue.message == (
        "« FAC-1 » est écrit à côté de l'étiquette de purchase_order, pas de invoice_number : "
        "champs peut-être intervertis"
    )


def test_a_label_written_after_the_value_does_not_count() -> None:
    doc = doc_of("FAC-1 Bon de commande")
    assert label_issues(ground(RawInvoice(invoice_number="FAC-1"), doc), doc) == []


def test_vendor_under_the_customer_label_is_reported() -> None:
    doc = doc_of("Facturé à\nDurand")
    (issue,) = label_issues(ground(RawInvoice(vendor=RawParty(name="Durand")), doc), doc)
    assert (issue.code, issue.field, issue.severity) == (
        "vendor_in_customer_block",
        "vendor.name",
        "warning",
    )
    assert issue.message == (
        "« Durand » se trouve dans le bloc client : fournisseur et client peut-être intervertis"
    )
    same_line = doc_of("Client : Durand")
    assert label_issues(ground(RawInvoice(vendor=RawParty(name="Durand")), same_line), same_line)


def test_customer_label_two_lines_above_is_too_far() -> None:
    doc = doc_of("Client\n12 rue X\nDurand")
    assert label_issues(ground(RawInvoice(vendor=RawParty(name="Durand")), doc), doc) == []


def test_customer_label_only_matters_for_the_vendor_name() -> None:
    doc = doc_of("Client FAC-1")
    assert label_issues(ground(RawInvoice(invoice_number="FAC-1"), doc), doc) == []


@pytest.mark.parametrize(
    ("currency", "text", "grounded"),
    [
        ("EUR", "Total 10 EUR", True),
        ("EUR", "Total 10 €", True),
        ("EUR", "Total 10 euros", True),
        ("EUR", "Total 10 $", False),
        ("USD", "Total 10 €", False),
        (None, "rien", True),
    ],
)
def test_currency_must_appear_as_code_symbol_or_word(
    currency: str | None, text: str, grounded: bool
) -> None:
    issues = currency_issues(currency, doc_of(text))
    if grounded:
        assert issues == []
    else:
        (issue,) = issues
        assert (issue.code, issue.field, issue.severity) == (
            "currency_not_grounded",
            "currency",
            "warning",
        )
        assert issue.message == f"ni « {currency} » ni son symbole n'apparaissent sur le document"
