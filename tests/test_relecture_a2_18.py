"""Défauts trouvés par la relecture neuve n° 18 (lot A2), figés avant correction."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.grounding import ground, label_issues, title_issues
from invoice_ai.domain.models import LineItem, Party, RawInvoice, RawParty, VatLine
from invoice_ai.domain.rules import validate
from invoice_ai.domain.structured import xml_visible_issues
from tests.test_modele_francais import CTX, codes
from tests.test_relecture_a2_4 import plain
from tests.test_relecture_a2_6 import page


def placed(lines: list[list[tuple[int, str]]]) -> OcrDocument:
    """Page dont chaque ligne est une liste de (x, texte) : des colonnes."""
    words = []
    for n, segments in enumerate(lines):
        for x0, text in segments:
            x = x0
            for w in text.split():
                words.append(OcrWord(w, 0.99, BBox(x, n * 20, len(w) * 8, 15), n))
                x += len(w) * 8 + 6
    return OcrDocument("x.png", "ocr", (OcrPage(1, 1000, 1000, tuple(words)),))


def label_codes(raw: RawInvoice, document: OcrDocument) -> list[tuple[str, str | None]]:
    return [(i.code, i.field) for i in label_issues(ground(raw, document), document)]


# 1. En-tête à deux colonnes --------------------------------------------------------------------


@pytest.mark.parametrize("label", ["Client", "Facturé à :"])
def test_customer_label_in_the_other_column(label: str) -> None:
    document = placed(
        [
            [(10, "FACTURE N° FA-1")],
            [(10, "Fournisseur"), (600, label)],
            [(10, "DURAND SAS"), (600, "MARTIN SARL")],
        ]
    )
    raw = RawInvoice(vendor=RawParty(name="DURAND SAS"))
    assert ("vendor_in_customer_block", "vendor.name") not in label_codes(raw, document)


def test_vendor_under_the_customer_label_is_still_flagged() -> None:
    document = placed([[(10, "FACTURE N° FA-1")], [(10, "Facturé à :")], [(10, "DURAND SAS")]])
    raw = RawInvoice(vendor=RawParty(name="DURAND SAS"))
    assert ("vendor_in_customer_block", "vendor.name") in label_codes(raw, document)


# 2. « Date : … N° : … » ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Date : 05/12/2026 N° : FA-2026-0142",
        "Date : 05/12/2026 Numéro : FA-2026-0142",
        "Date : 05/12/2026 Numéro de facture : FA-2026-0142",
        "Date : 05/12/2026 Référence : FA-2026-0142",
    ],
)
def test_invoice_number_after_a_date_on_the_same_line(line: str) -> None:
    raw = RawInvoice(invoice_number="FA-2026-0142")
    assert label_codes(raw, page(f"FACTURE\n{line}")) == []


# 3. Titre sur deux lignes ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("second", "kind"), [("d'acompte n° 1", "prepayment"), ("d'avoir n° 3", "credit_note")]
)
def test_title_on_two_lines(second: str, kind: str) -> None:
    document = page(f"Dupont SARL\nFACTURE\n{second}\nTotal TTC 3 600,00")
    issues = title_issues("invoice", document)
    assert [i.code for i in issues] == ["document_type_unconfirmed"]
    assert kind in issues[0].message


def test_invoice_title_followed_by_its_number_is_an_invoice() -> None:
    assert title_issues("invoice", page("Dupont SARL\nFACTURE\nN° FA-12 du 05/12/2026")) == []


# 4. RIB sur la page d'un Factur-X -------------------------------------------------------------


def test_iban_shown_as_a_french_rib() -> None:
    inv = plain(vendor=Party(name="Dupont", iban="FR7630006000011234567890189"))
    text = (
        "FACTURE N° FA-1\nTotal TTC 1 200,00 €\n"
        "Banque 30006 Guichet 00001 Compte 12345678901 Clé 89"
    )
    assert [i.code for i in xml_visible_issues(inv, text) if i.field == "vendor.iban"] == []
    other = "FACTURE N° FA-1\nTotal TTC 1 200,00 €\nBanque 30004 Guichet 00001 Compte 99999999999"
    assert [i.code for i in xml_visible_issues(inv, other) if i.field == "vendor.iban"] == [
        "xml_visible_mismatch"
    ]


# 5. TVA arrondie ligne par ligne ---------------------------------------------------------------


def test_vat_rounded_per_line_on_a_long_invoice() -> None:
    # 40 lignes à 0,99 HT : TVA arrondie par ligne 40 × 0,20 = 8,00 ; sur le total 7,92.
    lines = [LineItem(description=f"article {i}", amount=Decimal("0.99")) for i in range(40)]
    inv = plain(
        subtotal=Decimal("39.60"),
        tax_amount=Decimal("8.00"),
        total=Decimal("47.60"),
        line_items=lines,
        vat_breakdown=[VatLine(base=Decimal("39.60"), rate=Decimal(20), amount=Decimal("8.00"))],
    )
    found = codes(validate(inv, CTX))
    assert ("tax_rate_mismatch", "tax_amount") not in found
    assert ("vat_breakdown_mismatch", "vat_breakdown.0.amount") not in found


def test_short_invoice_keeps_the_tight_tolerance() -> None:
    inv = plain(tax_amount=Decimal("200.08"), total=Decimal("1200.08"))
    assert ("tax_rate_mismatch", "tax_amount") in codes(validate(inv, CTX))
