"""Page scannée lue deux fois, identifiants prouvés par leur clé (GRILLE B2).

Tout se joue sur des mots construits, sans Tesseract, sauf le dernier test.
"""

from __future__ import annotations

import random
import string
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from PIL import Image
from stdnum.exceptions import ValidationError

from invoice_ai.domain.anonymize import sensitive_words
from invoice_ai.domain.circuit import parse_iban
from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import (
    OCR_THRESHOLD,
    ground,
)
from invoice_ai.domain.iban import check_iban, is_iban
from invoice_ai.domain.models import Invoice, RawInvoice
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.domain.rules import RuleContext, validate
from invoice_ai.ocr import loader
from invoice_ai.ocr.checksum import PROVEN, check_identifiers
from invoice_ai.ocr.crosscheck import is_proven_vat
from invoice_ai.ocr.limits import OcrLimitError
from invoice_ai.ocr.merge import ADDED_CONFIDENCE, DISPUTED, MAX_LETTERS, MAX_WORDS, merge
from invoice_ai.ocr.tesseract import PAGE_LAYOUT, SPARSE_TEXT
from invoice_ai.pipeline import Result, process_document
from tests.einvoice_samples import Sample, facturx_pdf
from tests.test_ocr import needs_tesseract

CHAR, HEIGHT = 10, 20


def row(text: str, top: int, line: int, conf: float = 0.95, left: int = 0) -> list[OcrWord]:
    """Mots d'une rangée ; `_` vaut un blanc de deux caractères, qui sépare deux cellules."""
    words = []
    for token in text.split(" "):
        name = token.strip("_")
        left += 4 * CHAR * (len(token) - len(token.lstrip("_")))
        words.append(OcrWord(name, conf, BBox(left, top, CHAR * len(name), HEIGHT), line))
        left += CHAR * (len(name) + 1)
    return words


def lines(words: Sequence[OcrWord]) -> list[str]:
    found: dict[int, list[OcrWord]] = {}
    for word in words:
        found.setdefault(word.line, []).append(word)
    return [
        " ".join(w.text for w in sorted(found[n], key=lambda w: w.bbox.left)) for n in sorted(found)
    ]


# --- Deux lectures réunies ----------------------------------------------------------------------


def random_page(rng: random.Random) -> list[OcrWord]:
    words: list[OcrWord] = []
    for line in range(rng.randint(1, 12)):
        left = rng.randint(0, 200)
        for _ in range(rng.randint(1, 7)):
            text = "".join(rng.choices(string.ascii_letters + string.digits, k=rng.randint(1, 9)))
            box = BBox(left, 60 * line, CHAR * len(text), HEIGHT)
            words.append(OcrWord(text, rng.uniform(0.3, 0.97), box, line))
            left += box.width + rng.choice([CHAR, CHAR, 60, 150])
    return words


def test_the_same_page_read_twice_is_that_page() -> None:
    rng = random.Random(1)
    for _ in range(200):
        page = random_page(rng)
        assert lines(merge(page, page)) == lines(page)


def test_missed_numbers_come_back_on_their_line_and_nothing_else_is_added() -> None:
    """Chaque lecture saute des mots au hasard : la réunion a tous ceux de la première, et les
    nombres que la seconde voit seule, une seule fois, sur leur ligne. Ni texte ni ligne ajoutés."""
    rng = random.Random(2)
    added = 0
    for _ in range(400):
        page = [w if rng.random() < 0.5 else replace(w, text=str(len(w.text)) * len(w.text))
                for w in random_page(rng)]  # fmt: skip
        first = [w for w in page if rng.random() < 0.7]
        second = [w for w in page if rng.random() < 0.9]
        merged = merge(first, second)
        seen = Counter(w.text for w in merged)
        assert not seen - Counter(w.text for w in page)
        assert not Counter(w.text for w in first) - seen
        tops = {w.line: w.bbox.top for w in merged}
        assert all(w.bbox.top == tops[w.line] for w in merged)
        assert sorted(tops.values()) == sorted({w.bbox.top for w in first})
        new = [w for w in merged if (w.text, w.bbox) not in {(f.text, f.bbox) for f in first}]
        assert all(w.text.isdigit() and w.confidence == DISPUTED for w in new), new
        added += len(new)
    assert added > 200


def test_a_missed_total_joins_its_label() -> None:
    first = row("Total TTC", 100, 0) + row("Merci", 200, 1)
    second = row("120,00 €", 101, 0, left=400) + row("1", 40, 1, left=300)
    assert lines(merge(first, second)) == ["Total TTC 120,00", "Merci"]


def test_the_surer_reading_of_a_number_wins_and_keeps_its_line() -> None:
    first = row("Total", 0, 0) + row("Facture FAC-0O12", 40, 1, conf=0.4)
    second = row("Facture FAC-0012", 40, 0, conf=0.9)
    merged = merge(first, second)
    assert lines(merged) == ["Total", "Facture FAC-0012"]
    assert {w.line for w in merged if w.bbox.top == 40} == {1}


@pytest.mark.parametrize(
    ("second", "conf"),
    [("FAC-0012", 0.3), ("Fac-lure", 0.9)],  # moins sûre ; sans chiffre
)
def test_the_first_reading_stays_otherwise(second: str, conf: float) -> None:
    first = row("FAC-0O12", 0, 0, conf=0.4)
    assert lines(merge(first, row(second, 0, 0, conf=conf))) == ["FAC-0O12"]


def test_a_better_read_value_never_erases_its_label() -> None:
    first = row("Facture n° 2026-17", 0, 0, conf=0.5)
    second = [w for w in row("Facture n° 2026-17", 0, 0, conf=0.95) if w.text == "2026-17"]
    second = [OcrWord("2026-11", 0.95, second[0].bbox, 0)]
    merged = merge(first, second)
    assert lines(merged) == ["Facture n° 2026-11"]
    assert merged[-1].confidence <= DISPUTED  # contredite : montrée à un humain


def misread(rng: random.Random, page: list[OcrWord]) -> list[OcrWord]:
    """Une lecture plausible de cette page : mots sautés, altérés, coupés ou collés, avec une
    confiance qui ne dit rien de leur justesse."""
    seen = []
    for word in page:
        word = replace(word, confidence=rng.uniform(0.0, 0.97))
        what = rng.random()
        if what < 0.1:
            continue
        if what < 0.3:
            i = rng.randrange(len(word.text))
            text = word.text[:i] + rng.choice(["", *"0159OSl.,-—|"]) + word.text[i + 1 :]
            word = replace(word, text=text or "|")
        elif what < 0.35:
            word = replace(word, text=rng.choice(["—", "|", "-", "1"]) + word.text)
        elif what < 0.45 and len(word.text) > 2:
            cut = rng.randrange(1, len(word.text))
            box = word.bbox
            seen.append(
                replace(word, text=word.text[:cut], bbox=replace(box, width=CHAR * cut - 2))
            )
            rest = replace(box, left=box.left + CHAR * cut, width=box.width - CHAR * cut)
            word = replace(word, text=word.text[cut:], bbox=rest)
        seen.append(word)
    return seen


PIECES = ["Total", "Facture", "n°", "FA", "-", "2026", "0012", "1", "234,56", "-540,00", "€",
          "11/06/2027", "REQ0001931", "S322586", "20%", "|"]  # fmt: skip


def test_every_sure_word_is_a_word_of_the_first_reading() -> None:
    """Porte : dans la page réunie, un mot qui n'est pas douteux est un mot de la première lecture,
    inchangé : même texte, même place, même confiance. Et aucune étiquette n'est perdue."""
    rng = random.Random(8)
    kept = 0
    for _ in range(1500):
        page: list[OcrWord] = []
        for n in range(rng.randint(1, 4)):
            texts = rng.choices(PIECES, k=rng.randint(1, 7))
            page += row(" ".join(rng.choice(["", "", "_"]) + t for t in texts), 40 * n, n)
        first, second = misread(rng, page), misread(rng, page)
        original = {(w.text, w.bbox, w.confidence) for w in first}
        merged = [(w.text, w.bbox, w.confidence) for w in merge(first, second)]
        sure = [w for w in merged if w[2] != DISPUTED]
        assert set(sure) <= original
        labels = {w[:2] for w in original if w[0].isalpha() and len(w[0]) > MAX_LETTERS}
        assert labels <= {w[:2] for w in merged}
        kept += sum(confidence >= OCR_THRESHOLD for _, _, confidence in sure)
    assert kept > 1000  # la porte laisse passer ce qui était sûr


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Facture n* 235481-92", "Facture n° 235481-92"),  # « Z35481-92 », étiquette lue autrement
        ("Facture n° 235481-92", "Facture n° 235481-92."),
        ("581,48", "581,48"),  # « - 581,48 », signe perdu par les deux lectures
        ("Total 870,93", "Total: 870,93"),  # « - 56 870,93 »
        ("235481-92", "235481-92"),
    ],
)
def test_two_readings_that_agree_prove_nothing(first: str, second: str) -> None:
    """Le même moteur sur la même image se trompe deux fois pareil : le mot reste douteux."""
    merged = merge(row(first, 0, 0, conf=0.6), row(second, 0, 0, conf=0.93))
    assert all(w.confidence <= 0.6 for w in merged), merged


@pytest.mark.parametrize(
    ("first", "second", "conf", "disputed"),
    [
        ("FA-2025-00210", "FA-2025-00216", 0.86, True),
        ("FA-2025-00210", "FA-2025-00216", 0.30, False),  # lecture contraire trop faible
        ("31,544.10", "31,54410", 0.94, True),
        ("FAC07301", "FACO301", 0.93, True),
        ("-540,00", "540,00", 0.9, True),
        ("12345,60", "2345,60", 0.9, True),
        ("04.04,2026", "04.04.2026", 0.86, True),
        ("1234,56|", "1234,56", 0.86, False),  # filet du tableau
        ("|234,56", "234,56", 0.92, False),  # « 1234,56 » : le texte de la première reste
        ("—540,00", "540,00", 0.92, True),
        ("Total", "Tutal", 0.86, False),
    ],
)
def test_two_sure_readings_that_disagree_on_a_number_are_a_doubt(
    first: str, second: str, conf: float, disputed: bool
) -> None:
    for a, b in ((0.85, conf), (min(0.95, conf + 0.05), conf)):
        [word] = merge(row(first, 0, 0, conf=a), row(second, 0, 0, conf=b))
        assert word.confidence == (DISPUTED if disputed else a), word


@pytest.mark.parametrize(
    ("first", "second", "conf"),
    [
        ("Total 120,00", "Total 1 120,00", 0.96),  # le « 1 » vu par la seconde seule
        ("Total 540,00", "Total - 540,00", 0.80),  # le signe aussi
    ],
)
@pytest.mark.parametrize("left", [72, 300])  # même cellule que l'étiquette, ou une autre
def test_a_digit_or_a_sign_the_first_reading_missed_is_a_doubt(
    first: str, second: str, conf: float, left: int
) -> None:
    label, number = row(first, 0, 0)
    number = replace(number, bbox=replace(number.bbox, left=left))
    right = [label, number]
    gap = OcrWord(second.split()[1], conf, BBox(left - 14, 0, 8, HEIGHT), 0)
    seen = [replace(label, confidence=conf), gap, replace(number, confidence=conf)]
    merged = merge(right, seen)
    assert next(w for w in merged if w.text == number.text).confidence == DISPUTED, merged


@pytest.mark.parametrize("read", ["—540,00", "|234,56", "FA-2026-00|"])
def test_an_edge_read_once_never_validates_the_value_without_it(read: str) -> None:
    """Le « 1 » de « 1234,56 » lu « | », le signe lu « — » : la valeur nue n'est pas sur la page
    pour la première lecture, elle ne le devient pas grâce à la seconde."""
    bare = read.strip("—|")
    merged = merge(row(read, 0, 0, conf=0.85), row(bare, 0, 0, conf=0.92))
    assert merged[0].text == read or merged[0].confidence == DISPUTED


def test_a_label_stays_as_the_first_reading_writes_it() -> None:
    first = row("Total HT 100,00", 0, 0, conf=0.85)
    assert merge(first, row("Tolal HI 100,00", 0, 0, conf=0.95)) == tuple(first)


@pytest.mark.parametrize(
    "missed",
    ["Pas d'escompte pour paiement anticipé", "Escompte 2 % sous 8 jours", "Votre réf. : 4512",
     "Relevé d'identité bancaire 30006 00001", "Zone artisanale", "an"],
)  # fmt: skip
@pytest.mark.parametrize("top", [0, 12, 30, 40, 80])
def test_no_text_and_no_line_is_ever_added(missed: str, top: int) -> None:
    """Un texte de plus à côté du titre, du bloc client ou du net à payer y éteindrait une alerte
    levée sur la première lecture."""
    first = row("Client", 0, 0, left=700) + row("ACME Conseil SAS", 30, 1, left=700)
    first += row("Net à payer 800,00", 80, 2, left=700)
    assert merge(first, first + row(missed, top, 9)) == tuple(first)


IBAN = "FR76 3000 6000 0112 3456 7890 189"
READ: dict[str, object] = {
    "language": "fr", "document_type": "Facture", "invoice_number": "FA-2026-0012",
    "invoice_date": "01/06/2026", "due_date": "30/06/2026", "currency": "EUR",
    "vendor": {"name": "Plomberie Martin SARL", "vat_id": "FR40303265045", "iban": IBAN},
    "customer": {"name": "ACME Conseil SAS"},
    "subtotal": "1000,00", "tax_rate": "20 %", "tax_amount": "200,00", "total": "1200,00",
    "line_items": [{"description": "Pose", "quantity": "1", "unit_price": "1000,00",
                    "amount": "1000,00"}],
}  # fmt: skip
PAGE: list[tuple[str, int, int]] = [
    ("Plomberie Martin SARL", 50, 40), ("N° FA-2026-0012", 700, 100), ("Date 01/06/2026", 700, 140),
    ("Échéance 30/06/2026", 700, 180), ("ACME Conseil SAS", 700, 270), ("Pose", 50, 500),
    ("1", 600, 500), ("1000,00", 700, 500), ("1000,00", 900, 500), ("Total HT", 700, 700),
    ("1000,00", 900, 700), ("TVA 20 %", 700, 740), ("200,00", 900, 740), ("Total TTC", 700, 780),
    ("1200,00 €", 900, 780), ("N° TVA FR40303265045", 50, 1000), (f"IBAN {IBAN}", 50, 1040), ("Facture", 50, 1080),
]  # fmt: skip
Cells = list[tuple[str, int, int]]


def scanned(cells: Cells, conf: float = 0.9) -> tuple[OcrWord, ...]:
    tops = sorted({top for _, _, top in cells})
    placed = sorted(cells, key=lambda c: (c[2], c[1]))
    return tuple(
        w for text, left, top in placed for w in row(text, top, tops.index(top), conf, left)
    )


def processed(
    first: Cells, second: Cells | None, read: dict[str, object], known: str | None = None
) -> Result:
    """Chaîne complète ; sans seconde lecture, la page telle que la première seule l'a vue."""
    words = scanned(first)
    page = OcrPage(1, 1240, 1754, words)
    if second is not None:
        both = check_identifiers(merge(words, scanned(second, 0.95)))
        page = replace(page, words=both, first_reading=words)
    document = OcrDocument("x", "ocr", (page,))

    class Fixed:
        def extract(self, _: OcrDocument) -> RawInvoice:
            return RawInvoice.model_validate(read)

    context = RuleContext(today=date(2026, 6, 15))
    if known is not None:
        context = replace(context, known_ibans=lambda _: frozenset({known}))
    return process_document(
        Path("x.png"), loader=lambda _: document, extractor=Fixed(), context=context
    )


def alerts(first: Cells, second: Cells | None, read: dict[str, object]) -> set[str]:
    result = processed(first, second, read)
    found = [(i.code, i.field) for i in result.issues if i.severity != "info"]
    assert len(found) == len(set(found))
    assert (result.status == "approved") is (not found)
    return {code for code, _ in found}


NET: Cells = [("Règlement déjà reçu", 700, 820), ("400,00", 900, 820), ("Net à payer", 700, 860)]


@pytest.mark.parametrize(
    ("printed", "misread", "change", "code"),
    [
        *(([*NET, ("800,00 €", 900, 860)], [*NET, (text, 900, 860)], {}, "deposit_unread")
          for text in ("800.00 €", "800 00 €", "80000 €", "800,006")),
        ([*NET, ("800,00 €", 900, 860)],
         [*NET[:2], ("Net 4 payer", 700, 860), ("800,00 €", 900, 860)], {}, "deposit_unread"),
        ([("DEVIS", 700, 60)], [("-", 50, 60), ("DEVIS", 700, 60)], {"document_type": None},
         "document_type_unconfirmed"),
        ([("FACTURE RECTIFICATIVE", 700, 60)],
         [("04 72 00 11 22", 50, 60), ("FACTURE RECTIFICATIVE", 700, 60)], {}, "correction_unread"),
    ],
)  # fmt: skip
def test_the_second_reading_never_silences_an_alert_on_the_text(
    printed: Cells, misread: Cells, change: dict[str, object], code: str
) -> None:
    """Le modèle n'a lu ni l'acompte, ni le type : aucune valeur ne porte le doute, seul le texte de
    la page peut alerter."""
    read = {**READ, **change}
    assert alerts([*PAGE, *printed], None, read) == {code}
    assert alerts([*PAGE, *printed], [*PAGE, *misread], read) == {code}


def test_a_client_taken_for_the_vendor_is_caught_on_the_first_reading() -> None:
    first = [("Client :", 540, 270), *PAGE]
    read = {**READ, "vendor": {**READ["vendor"], "name": "ACME Conseil SAS"}, "customer": {}}  # type: ignore[dict-item]
    for second in (None, first, [("C1 :", 540, 270), *PAGE]):
        assert "vendor_in_customer_block" in alerts(first, second, read)


def test_a_total_written_beside_another_label_is_caught_on_the_first_reading() -> None:
    """« Total HT 1200,00 », relu « Total H7 » : l'étiquette qui contredit le TTC a disparu."""
    first = [("Total HT" if text == "Total TTC" else text, *at) for text, *at in PAGE]
    second = [("Total H7" if top == 780 and left == 700 else text, left, top)
              for text, left, top in first]  # fmt: skip
    assert alerts(first, None, READ) == alerts(first, second, READ) == {"label_mismatch"}


def without(field: str) -> dict[str, object]:
    vendor = READ["vendor"]
    assert isinstance(vendor, dict)
    return {**READ, "vendor": {k: v for k, v in vendor.items() if k != field}}


@pytest.mark.parametrize("printed", [True, False])
def test_the_vat_number_of_the_client_never_becomes_the_vendors(printed: bool) -> None:
    """« Facturé à » relu « Facturé 4 » : le bloc client n'était plus reconnu, et son n° de TVA,
    de clé juste, était repris pour le fournisseur."""
    page = [cell for cell in PAGE if printed or not cell[0].startswith("N° TVA")]
    page.append(("N° TVA FR83404833048", 700, 300))
    first, second = ([*page, (label, 700, 240)] for label in ("Facturé à :", "Facturé 4 :"))
    result = processed(first, second, without("vat_id"))
    assert result.invoice is not None
    assert result.invoice.vendor.vat_id == ("FR40303265045" if printed else None)


def test_a_changed_iban_is_reported_when_the_second_reading_breaks_it() -> None:
    """Vraie lecture (doc-0128) : « FR05 1610 … », relu « FROS5 1610 … », oublié par le modèle."""
    page = [cell for cell in PAGE if not cell[0].startswith("IBAN")]
    first, second = (
        [*page, (f"IBAN : {start} 1610 1701 8587 2063 1347 901", 50, 1040)]
        for start in ("FR05", "FROS5")
    )
    for other in (None, first, second):
        result = processed(first, other, without("iban"), known=IBAN.replace(" ", ""))
        assert "iban_changed" in {i.code for i in result.issues}, other


@pytest.mark.parametrize(
    ("line", "seen", "code"),
    [("Total TTC 1 299,00 €", "Total TTC 1 200,00 €", "xml_visible_mismatch"),
     ("Total TTC 1 200,00 USD", "Total TTC 1 200,00 €", "currency_not_grounded")],
)  # fmt: skip
def test_a_scanned_facturx_is_compared_with_both_readings(
    tmp_path: Path, line: str, seen: str, code: str
) -> None:
    """La page visible contredit le XML ; la seconde lecture, seule, lui donne raison."""
    sample = Sample()
    top = [("FACTURE FA-2026-0042", 50, 40), ("Blanchet SAS", 50, 80),
           (f"TVA {sample.vendor_vat}", 50, 120), (f"IBAN {sample.iban}", 50, 160)]  # fmt: skip
    first, second = (scanned([*top, (text, 50, 300)]) for text in (line, seen))
    page = OcrPage(1, 1240, 1754, second, first)

    class NoModel:
        def extract(self, _: OcrDocument) -> RawInvoice:
            raise AssertionError("le XML fait foi")

    path = facturx_pdf(tmp_path / "f.pdf")
    codes = []
    for pages in ((replace(page, first_reading=None),), (page,)):
        document = OcrDocument("x", "ocr", pages)
        result = process_document(
            path,
            loader=lambda _, d=document: d,  # type: ignore[misc]
            extractor=NoModel(),
            context=RuleContext(today=date(2026, 1, 20)),
        )
        codes.append(code in {i.code for i in result.issues})
    assert codes == [False, True]


def test_an_identifier_recognised_by_one_reading_is_masked() -> None:
    first, second = (
        scanned([(f"IBAN : {start} 1610 1701 8587 2063 1347 901", 50, 40)])
        for start in ("FR05", "FROS5")
    )
    for page in (OcrPage(1, 1240, 1754, second, first), OcrPage(1, 1240, 1754, first, second)):
        hidden = {item.bbox for item in sensitive_words(page)}
        assert {w.bbox for w in first[2:]} <= hidden
    assert len(sensitive_words(replace(page, words=first))) == len(first[2:])


def test_the_same_page_read_twice_raises_no_alert() -> None:
    assert alerts(PAGE, None, READ) == alerts(PAGE, PAGE, READ) == set()


def test_one_disputed_word_makes_the_whole_value_doubtful() -> None:
    """« FA - 2026 - 0012 » relu « FA - 2026 - 0072 » : la moyenne des cinq mots noierait le
    doute."""
    merged = merge(
        row("FA - 2026 - 0012", 0, 0, conf=0.96), row("FA - 2026 - 0072", 0, 0, conf=0.97)
    )
    document = OcrDocument("x", "ocr", (OcrPage(1, 600, 800, tuple(merged)),))
    for number in ("FA - 2026 - 0072", "FA - 2026 - 0012"):
        found = ground(RawInvoice(invoice_number=number), document)["invoice_number"]
        assert found.confidence < OCR_THRESHOLD


def test_a_letter_seen_between_two_words_of_a_cell_is_not_added() -> None:
    first = [*row("Net", 0, 0), *row("payer 800,00", 0, 0, left=50)]
    second = [*first, OcrWord("à", 0.95, BBox(36, 0, 8, HEIGHT), 0)]
    assert merge(first, second) == tuple(first)


def test_a_number_seen_by_the_second_reading_alone_is_doubtful() -> None:
    merged = merge(row("Total", 0, 0), row("5,10", 0, 0, conf=0.96, left=400))
    assert [(w.text, w.confidence) for w in merged[1:]] == [("5,10", DISPUTED)]


def test_a_page_of_dust_is_left_to_the_first_reading() -> None:
    dust = [OcrWord("1", 0.9, BBox(30 * (i % 60), 30 * (i // 60), 10, 20), i // 60)
            for i in range(MAX_WORDS + 1)]  # fmt: skip
    first = row("Total 12,00", 0, 0)
    assert merge(first, dust) == tuple(first)
    assert merge(dust, first) == tuple(dust)


def test_a_table_rule_read_as_a_tall_word_does_not_swallow_its_neighbours() -> None:
    tall = OcrWord("|", 0.9, BBox(0, 0, 4, 200), 0)
    texts = ("HT 100,00", "TVA 20,00")
    first = [tall, *(w for n, text in enumerate(texts) for w in row(text, 40 * n, n, left=10))]
    second = [w for n, text in enumerate(texts) for w in row(text, 40 * n, n, conf=0.97, left=10)]
    assert lines(merge(first, second)) == ["| HT 100,00", "TVA 20,00"]


def test_a_longer_reading_of_the_same_place_is_not_added_twice() -> None:
    merged = merge(row("12", 0, 0, conf=0.9), row("1234,56", 0, 0, conf=0.95))
    assert [(w.text, w.confidence) for w in merged] == [("1234,56", DISPUTED)]


def test_noise_seen_by_the_second_reading_alone_is_left_out() -> None:
    first = row("Total 12,00", 0, 0)
    weak = ADDED_CONFIDENCE - 0.01
    for noise in (row("71,8", 0, 0, conf=weak, left=400), row("— |", 0, 0, left=400)):
        assert merge(first, noise) == tuple(first)
    assert merge([], row("Total 12,00", 0, 0)) == ()
    assert merge([], []) == ()


def test_a_minus_sign_seen_by_one_reading_is_kept() -> None:
    first = row("- 1 245,0O", 0, 0, conf=0.5)
    second = [w for w in row("- 1 245,00", 0, 0, conf=0.9) if w.text != "-"]
    assert lines(merge(first, second)) == ["- 1 245,00"]


# --- Identifiants prouvés par leur clé ----------------------------------------------------------

LOOKALIKES = {"0": "OQD", "1": "IL|][!", "2": "Z", "5": "S$", "6": "G", "8": "B"}


def french_iban(rng: random.Random) -> str:
    body = "".join(rng.choices(string.digits, k=23))
    keys = [f"FR{key:02d}{body}" for key in range(2, 99)]
    return next((k for k in keys if is_iban(k)), "") or french_iban(rng)


def french_vat(rng: random.Random) -> str:
    while True:
        siren = "".join(rng.choices(string.digits, k=9))
        digits = [int(c) for c in siren]
        doubled = [d if i % 2 == 0 else (2 * d - 9 if d > 4 else 2 * d)
                   for i, d in enumerate(digits)]  # fmt: skip
        if sum(doubled) % 10 == 0:
            return f"FR{(12 + 3 * (int(siren) % 97)) % 97:02d}{siren}"


def grouped(value: str, size: int = 4) -> str:
    return " ".join(value[i : i + size] for i in range(0, len(value), size))


def read_back(text: str, conf: float = 0.4) -> tuple[str, list[float]]:
    words = check_identifiers(row(text, 0, 0, conf=conf))
    return " ".join(w.text for w in words), [w.confidence for w in words]


@pytest.mark.parametrize("make", [french_iban, french_vat])
def test_a_right_key_proves_the_words(make) -> None:  # type: ignore[no-untyped-def]
    rng = random.Random(3)
    for _ in range(60):
        value = grouped(make(rng))
        text, confidence = read_back(f"IBAN : {value} BIC")
        assert text == f"IBAN : {value} BIC"
        assert confidence == [0.4, 0.4, *[PROVEN] * len(value.split()), 0.4]


@pytest.mark.parametrize("make", [french_iban, french_vat])
def test_a_letter_in_place_of_a_digit_is_repaired(make) -> None:  # type: ignore[no-untyped-def]
    """Une ou deux lettres lues pour des chiffres : l'écriture vraie, ou rien, jamais une autre."""
    rng = random.Random(4)
    repaired = 0
    for _ in range(300):
        value = make(rng)
        spots = [i for i in range(2, len(value)) if value[i] in LOOKALIKES]
        wrong = list(value)
        for i in rng.sample(spots, min(len(spots), rng.choice([1, 2]))):
            wrong[i] = rng.choice(LOOKALIKES[value[i]])
        text, confidence = read_back(grouped("".join(wrong)))
        if confidence[0] == PROVEN:
            repaired += 1
            assert text == grouped(value), (text, value)
        else:
            assert text == grouped("".join(wrong))
    assert repaired >= 280


def test_a_digit_read_for_another_is_never_repaired() -> None:
    rng = random.Random(5)
    for _ in range(300):
        value = french_iban(rng)
        i = rng.randrange(4, len(value))
        wrong = value[:i] + rng.choice(string.digits.replace(value[i], "")) + value[i + 1 :]
        assert read_back(grouped(wrong)) == (grouped(wrong), [0.4] * len(grouped(wrong).split()))


@pytest.mark.parametrize(
    "text",
    [
        "DE811128135",
        "ATU10223006",
        "GR123456783",
        "IT00743110157",
        "NL004495445B07",  # vrai n° : …B01, les deux derniers chiffres ne sont pas couverts
        "FR4A103117057",  # vrai n° : FR44…, la clé à lettres passe une fois sur onze
    ],
)
def test_a_weak_key_proves_nothing(text: str) -> None:
    assert not is_proven_vat(text)
    assert read_back(text)[1] == [0.4]


def test_two_right_writings_prove_neither() -> None:
    """Un IBAN français peut porter des lettres : ici « SSOIO » et « SS01O » ont la clé juste."""
    text = "FR953980191338SSOIO57063054"
    assert is_iban(text) and is_iban("FR953980191338SS01O57063054")
    assert read_back(text) == (text, [0.4])


def test_a_label_is_never_part_of_an_identifier() -> None:
    rng = random.Random(9)
    for _ in range(300):
        siret = "".join(rng.choices(string.digits, k=14))
        text = f"SIRET {siret} TVA {french_vat(rng)} IBAN {grouped(french_iban(rng))}"
        assert read_back(text)[0] == text


@pytest.mark.parametrize("label", ["TVA", "N° TVA intracommunautaire :", "VAT no.", "IBAN"])
def test_the_country_code_may_lose_one_letter_behind_its_label(label: str) -> None:
    value = french_vat(random.Random(6))
    assert read_back(f"{label} P{value[1:]}")[0] == f"{label} {value}"
    assert read_back(f"{label} XX{value[2:]}")[0] == f"{label} XX{value[2:]}"


@pytest.mark.parametrize(
    "number",
    ["FA-2025-0001336", "FA202501-00179", "FC20250100179", "PR20250100179", "F-202501-001440",
     "FA 2025 0001336", "TVA 20 % FA-2025-0001336", "TVA HR20250001336",
     "TVA sur les débits Facture FA-2025-0001336"],
)  # fmt: skip
def test_an_invoice_number_whose_key_is_right_by_chance_is_left_alone(number: str) -> None:
    assert is_proven_vat("FR20250001336") and is_proven_vat("FR20250100179")
    assert read_back(number) == (number, [0.4] * len(number.split()))


def test_an_amount_or_a_long_text_is_left_alone() -> None:
    for text in ("Total TTC 1 234,56 €", "OOOOOO111111SSSSSS", "a", "12 34 56 78 90"):
        assert read_back(text) == (text, [0.4] * len(text.split()))


# --- La clé d'un IBAN est faite de deux chiffres ------------------------------------------------

MISREAD = "FRG684719916054882439598573"
"""« FR66 8471 … » lu « FRG6 8471 … » (graine 107) : `stdnum` accepte sa clé."""


def test_an_iban_key_with_a_letter_is_refused_everywhere() -> None:
    right = MISREAD.replace("G", "6", 1)
    assert is_iban(right) and not is_iban(MISREAD)
    with pytest.raises(ValidationError):
        check_iban(MISREAD)
    with pytest.raises(ValueError, match="IBAN"):
        parse_iban(MISREAD)
    context = RuleContext(today=date(2026, 6, 1))

    def codes(iban: str) -> set[str]:
        invoice = Invoice.model_validate({"vendor": {"name": "X", "iban": iban}})
        return {i.code for i in validate(invoice, context)}

    assert "invalid_iban" in codes(MISREAD) and "invalid_iban" not in codes(right)
    text, confidence = read_back(grouped(MISREAD))
    assert text == grouped(right) and set(confidence) == {PROVEN}
    raw, _ = fill_missing_ids(RawInvoice(), f"IBAN : {MISREAD} BIC")
    assert raw.vendor.iban is None or not is_iban(raw.vendor.iban)


# --- Le vrai chargeur ---------------------------------------------------------------------------


@needs_tesseract
def test_the_loader_reads_a_scan_in_both_layouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    run = loader.run_tesseract

    def spy(image, settings=None, config=PAGE_LAYOUT):  # type: ignore[no-untyped-def]
        seen.append(config)
        return run(image, settings, config)

    monkeypatch.setattr(loader, "run_tesseract", spy)
    path = tmp_path / "vide.png"
    Image.new("L", (600, 400), 255).save(path)
    assert loader.load_document(path).words == []
    assert sorted(seen) == sorted([PAGE_LAYOUT, SPARSE_TEXT])


def test_a_control_reading_that_takes_too_long_never_rejects_the_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seule la première lecture est obligatoire : les autres ne servent qu'à la contrôler."""
    data = {"text": ["12,50"], "conf": [40.0], "block_num": [1], "par_num": [1], "line_num": [1],
            "left": [10], "top": [10], "width": [50], "height": [20]}  # fmt: skip

    def slow(image, settings=None, config=PAGE_LAYOUT):  # type: ignore[no-untyped-def]
        if config == PAGE_LAYOUT:
            return data
        raise OcrLimitError("trop long")

    monkeypatch.setattr(loader, "run_tesseract", slow)
    path = tmp_path / "page.png"
    Image.new("L", (600, 400), 255).save(path)
    [word] = loader.load_document(path).words
    assert (word.text, word.confidence) == ("12,50", 0.4)
    assert loader.load_document(path).pages[0].first_reading is None

    def disagree(image, settings=None, config=PAGE_LAYOUT):  # type: ignore[no-untyped-def]
        return data if config == PAGE_LAYOUT else {**data, "text": ["12.50"], "conf": [90.0]}

    monkeypatch.setattr(loader, "run_tesseract", disagree)
    [page] = loader.load_document(path).pages
    assert (page.text, page.words[0].confidence) == ("12.50", DISPUTED)
    assert page.first_reading == (word,)

    def first_too_slow(image, settings=None, config=PAGE_LAYOUT):  # type: ignore[no-untyped-def]
        raise OcrLimitError("trop long")

    monkeypatch.setattr(loader, "run_tesseract", first_too_slow)
    with pytest.raises(OcrLimitError):
        loader.load_document(path)
