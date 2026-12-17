"""E2 : script d'anonymisation des vraies factures du pilote (lot T2).

Les données qui identifient une personne ou un compte disparaissent de la page ; ce qu'il faut
annoter (montants, dates, n° de facture) reste lisible ; le PDF produit n'a plus de couche texte.
"""

from __future__ import annotations

import re
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

from invoice_ai.cli import main
from invoice_ai.domain.anonymize import sensitive_words
from invoice_ai.domain.document import BBox, OcrPage, OcrWord
from invoice_ai.ocr import load_document
from invoice_ai.ocr.redact import redact

SECRETS = {
    "iban": "FR76 3000 6000 0112 3456 7890 189",
    "siret": "732 829 320 00074",
    "tva": "FR44 732829320",
    "courriel": "jean.durand@exemple.fr",
    "telephone": "06 12 34 56 78",
}
KEPT = ["FA-2026-0412", "05/12/2026", "1 234,56", "205,76"]
LINES = [
    "Dupont Plomberie SARL",
    f"SIRET {SECRETS['siret']} - TVA {SECRETS['tva']}",
    f"Tél. {SECRETS['telephone']} - {SECRETS['courriel']}",
    "Facturé à : M. Jean Durand",
    "Boulangerie Martin, 4 rue des Lilas",
    "FACTURE N° FA-2026-0412 du 05/12/2026",
    "Remplacement chauffe-eau 1 028,80",
    "TVA 20 % 205,76",
    "Total TTC 1 234,56 €",
    f"IBAN {SECRETS['iban']}",
]


def page_of(lines: list[str]) -> OcrPage:
    words = []
    for n, line in enumerate(lines):
        for i, text in enumerate(line.split()):
            words.append(OcrWord(text, 1.0, BBox(i * 60, n * 20, 50, 15), n))
    return OcrPage(1, 1000, 1000, tuple(words))


def masked_text(lines: list[str], terms: tuple[str, ...] = ()) -> str:
    page = page_of(lines)
    hidden = {m.bbox for m in sensitive_words(page, terms)}
    return "\n".join(
        " ".join("█" if w.bbox in hidden else w.text for w in line) for line in page.lines()
    )


def compact(text: str) -> str:
    return re.sub(r"\W", "", text).upper()


@pytest.mark.grille("E2", "anonymisation")
def test_sensitive_data_is_masked_and_amounts_kept() -> None:
    out = masked_text(LINES, ("Boulangerie Martin",))
    for kind, value in SECRETS.items():
        assert compact(value) not in compact(out), kind
    assert "Durand" not in out and "Boulangerie" not in out
    for value in KEPT:
        assert value in out, value


@pytest.mark.grille("E2", "anonymisation")
@pytest.mark.parametrize(
    "line",
    [
        "Total HT 123 456 789,00",
        "Quantité 100 000 000",
        "Date 12/11/2026 échéance 12/12/2026",
        "Total TTC 1 234 567,89 €",
    ],
)
def test_amounts_and_dates_are_never_taken_for_identifiers(line: str) -> None:
    assert masked_text([line]) == line


def write_pdf(path: Path) -> None:
    canvas = Canvas(str(path), pagesize=A4)
    canvas.setFont("Helvetica", 11)
    for n, line in enumerate(LINES):
        canvas.drawString(60, 780 - n * 24, line)
    canvas.save()


@pytest.mark.grille("E2", "anonymisation")
def test_redacted_pdf_has_no_text_layer_and_hides_the_secrets(tmp_path: Path) -> None:
    source = tmp_path / "vraie.pdf"
    write_pdf(source)
    report = redact(source, tmp_path / "out", ("Boulangerie Martin",))

    pdf = pdfium.PdfDocument(str(report.output))
    assert pdf[0].get_textpage().get_text_range().strip() == ""
    read = load_document(report.output).text
    for kind, value in SECRETS.items():
        assert compact(value) not in compact(read), kind
    assert "Durand" not in read and "Boulangerie" not in read
    assert "FA-2026-0412" in read and "1 234,56" in read
    assert report.masked["iban"] >= 1 and report.masked["terme"] == 2
    assert "FR76" not in repr(report)


@pytest.mark.grille("E2", "anonymisation")
def test_command_writes_one_file_per_invoice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "vraie.pdf"
    write_pdf(source)
    code = main(["anonymise", str(source), "--out", str(tmp_path / "lot"), "--masquer", "Martin"])
    assert code == 0
    assert (tmp_path / "lot" / "vraie-anonyme.pdf").exists()
    printed = capsys.readouterr().out
    assert "iban" in printed and "FR76" not in printed
