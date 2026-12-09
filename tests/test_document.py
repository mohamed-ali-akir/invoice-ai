from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord


def word(text: str, left: int, line: int, conf: float = 0.9) -> OcrWord:
    return OcrWord(text=text, confidence=conf, bbox=BBox(left, line * 20, 30, 12), line=line)


def test_text_follows_reading_order() -> None:
    page = OcrPage(
        1, 600, 800, (word("Total", 10, 2), word("FACTURE", 10, 1), word("42,00", 200, 2))
    )
    doc = OcrDocument("x.png", "ocr", (page,))
    assert doc.text == "FACTURE\nTotal 42,00"


def test_mean_confidence() -> None:
    page = OcrPage(1, 10, 10, (word("a", 0, 1, 0.5), word("b", 5, 1, 1.0)))
    assert OcrDocument("x", "ocr", (page,)).mean_confidence == 0.75
    assert OcrDocument("x", "ocr", ()).mean_confidence == 0.0
