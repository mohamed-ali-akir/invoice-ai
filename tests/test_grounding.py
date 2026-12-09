from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import ground, grounding_issues, locate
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
