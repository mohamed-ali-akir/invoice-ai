"""C4 : anti-fraude au-delà des sondes de l'audit.

IBAN copié sur celui d'un autre fournisseur, n° de TVA cherché dans le bloc fournisseur seulement,
limite de connexion par adresse IP en plus du compte, alerte au-delà d'un seuil global d'échecs,
IBAN de la couche texte proche de celui du rendu, n° de TVA sans étiquette relu (limites de P5).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from stdnum import iban as std_iban
from stdnum.eu import vat as std_vat

from invoice_ai.api.auth import LoginThrottle
from invoice_ai.domain.models import Invoice, Party, RawInvoice, RawParty
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.domain.rules import RuleContext, validate
from invoice_ai.ocr import load_document
from invoice_ai.ocr import loader as ocr_loader
from invoice_ai.ocr.crosscheck import OCR_CONFUSIONS, compact
from tests.test_api import app_parts, invoice  # noqa: F401  (fixtures)
from tests.test_modele_francais import CTX, codes
from tests.test_ocr import count_tesseract_calls
from tests.test_ocr_security import IMAGE_DPI, Draw, iban_image, invoice_with, needs_tesseract
from tests.test_relecture_a2_4 import plain
from tests.test_storage import make_store, new_doc, save_invoice

KNOWN = "FR7630006000011234567890189"
"""IBAN déjà payé au fournisseur « Dupont SARL »."""


def with_iban(iban: str, others: frozenset[str]) -> set[tuple[str, str]]:
    inv = plain(
        subtotal=Decimal(500), tax_amount=Decimal(100), tax_rate=Decimal(20), total=Decimal(600)
    )
    inv = inv.model_copy(update={"vendor": inv.vendor.model_copy(update={"iban": iban})})
    ctx = RuleContext(today=CTX.today, other_vendor_ibans=lambda _inv: others)
    return codes(validate(inv, ctx))


@pytest.mark.grille("C4", "iban_proche_autre_fournisseur")
@pytest.mark.parametrize(
    "iban",
    [
        "FR7630006000011234567890188",  # un caractère changé
        "FR7630006000011234567890981",  # deux caractères changés
    ],
)
def test_iban_close_to_another_vendor_is_an_error(iban: str) -> None:
    assert ("iban_like_other_vendor", "vendor.iban") in with_iban(iban, frozenset({KNOWN}))


@pytest.mark.grille("C4", "iban_proche_autre_fournisseur")
def test_iban_of_another_vendor_is_flagged() -> None:
    assert ("iban_of_other_vendor", "vendor.iban") in with_iban(KNOWN, frozenset({KNOWN}))


@pytest.mark.grille("C4", "iban_proche_autre_fournisseur")
def test_unrelated_iban_is_not_flagged() -> None:
    found = with_iban("DE89370400440532013000", frozenset({KNOWN}))
    assert not {c for c, _ in found} & {"iban_like_other_vendor", "iban_of_other_vendor"}
    found = with_iban("FR7630006000019999999999123", frozenset({KNOWN}))
    assert not {c for c, _ in found} & {"iban_like_other_vendor", "iban_of_other_vendor"}


@pytest.mark.grille("C4", "iban_proche_autre_fournisseur")
def test_store_lists_ibans_of_other_vendors_only(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    dupont = Party(name="Dupont SARL", vat_id="FR40303265045", iban=KNOWN)
    martin = Party(name="Martin SA", iban="FR7610107001011234567890129")
    for name, vendor in (("a", dupont), ("b", martin)):
        save_invoice(store, new_doc(store, tmp_path, name), Invoice(vendor=vendor), "approved")
    pending = new_doc(store, tmp_path, "c")
    assert store.other_vendor_ibans(pending, Invoice(vendor=Party(name="Martin SA"))) == {KNOWN}
    renamed = Invoice(vendor=Party(name="DUPONT", vat_id="FR 40303265045"))
    assert KNOWN not in store.other_vendor_ibans(pending, renamed)


@pytest.mark.grille("C4", "tva_bloc_fournisseur")
@pytest.mark.parametrize(
    "text",
    [
        "Facturé à :\nMartin SAS\nN° TVA : FR03552081317\n",
        "Client\nMartin SAS\nTVA intracom. FR03552081317\n\nConditions : 30 jours",
        "Adresse de facturation\nMartin SAS - TVA FR03552081317\n",
        "Bill to:\nMartin SAS\nVAT: FR03552081317\n",
    ],
)
def test_vat_number_in_customer_block_is_never_the_vendor_one(text: str) -> None:
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Dupont SARL")), text)
    assert raw.vendor.vat_id is None


@pytest.mark.grille("C4", "tva_bloc_fournisseur")
def test_vendor_vat_number_is_found_after_the_customer_block() -> None:
    text = (
        "Dupont SARL\n12 rue des Lilas, Lyon\nTVA FR40303265045\n\n"
        "Facturé à :\nMartin SAS\nN° TVA : FR03552081317\n"
    )
    raw, _ = fill_missing_ids(RawInvoice(vendor=RawParty(name="Dupont SARL")), text)
    assert raw.vendor.vat_id == "FR40303265045"


NOW = datetime(2026, 12, 13, 10, tzinfo=UTC)


@pytest.mark.grille("C4", "limite_ip")
def test_one_address_trying_many_accounts_is_blocked() -> None:
    throttle = LoginThrottle(max_failures=5, max_ip_failures=20)
    for n in range(20):
        assert throttle.attempt(f"user{n}", NOW, ip="203.0.113.7")
    assert not throttle.attempt("user99", NOW, ip="203.0.113.7")
    assert throttle.attempt("user99", NOW, ip="198.51.100.2")
    assert throttle.attempt("user99", NOW + timedelta(minutes=16), ip="203.0.113.7")


@pytest.mark.grille("C4", "limite_ip")
def test_successful_logins_do_not_fill_the_address_quota() -> None:
    throttle = LoginThrottle(max_failures=5, max_ip_failures=3)
    for _ in range(10):
        assert throttle.attempt("alice", NOW, ip="10.0.0.1")
        throttle.succeeded("alice", ip="10.0.0.1")


@pytest.mark.grille("C4", "limite_ip")
def test_login_page_blocks_an_address_spraying_accounts(
    app_parts: tuple[TestClient, object],  # noqa: F811
) -> None:
    client = app_parts[0]
    client.cookies.clear()
    statuses = [
        client.post("/login", data={"username": f"u{n}", "password": "x"}).status_code
        for n in range(21)
    ]
    assert statuses[:20] == [401] * 20
    assert statuses[20] == 429


@pytest.mark.grille("C4", "alerte_globale")
def test_global_failure_threshold_raises_one_alert(caplog: pytest.LogCaptureFixture) -> None:
    throttle = LoginThrottle(max_failures=5, max_ip_failures=1000, global_alert=10)
    with caplog.at_level(logging.WARNING, logger="invoice_ai.api.auth"):
        for n in range(25):
            throttle.attempt(f"user{n}", NOW, ip=f"10.0.0.{n}")
            throttle.failed(NOW)
    alerts = [r for r in caplog.records if "alerte" in r.getMessage()]
    assert len(alerts) == 1
    assert alerts[0].levelno == logging.ERROR


@pytest.mark.grille("C4", "alerte_globale")
def test_alert_is_raised_again_after_a_quiet_window(caplog: pytest.LogCaptureFixture) -> None:
    throttle = LoginThrottle(global_alert=3, max_ip_failures=1000)
    with caplog.at_level(logging.WARNING, logger="invoice_ai.api.auth"):
        for at in (NOW, NOW + timedelta(hours=1)):
            for _ in range(3):
                throttle.failed(at)
    assert len([r for r in caplog.records if "alerte" in r.getMessage()]) == 2


# --- Limites de P5 : IBAN de la couche texte proche du rendu, n° de TVA sans étiquette ---

LEGIT_RENDERED = "FR7630004000031234567890143"
CLOSE_PAIRS = [
    # (IBAN dessiné à l'encre, IBAN de la couche texte) : clés justes toutes les deux.
    ("FR7630004000031234567890143", "FR763000400003L234567890I43"),  # 2 confusions 1/L, 1/I
    ("FR7630004000031234567890143", "FR76300040000312345G78S0143"),  # 2 confusions 6/G, 9/S
    ("FR0324700514505452691493742", "FR032470051450545Z691493742"),  # 1 confusion 2/Z
    ("FR1562347816224868465260604", "FR156234781622486846S260604"),  # 1 confusion 5/S
    ("FR2325194410506133076511276", "FR2325194410506133D76511276"),  # 1 confusion 0/D
    ("FR7978505975852339591467468", "FR79785059758523395914G7468"),  # 1 confusion 6/G
    ("FR7630004000031234567890143", "FR7630004000031234567899843"),  # 2 chiffres (S5)
]


def white_iban_over_black(legit: str, fraud: str) -> Draw:
    def white_close_iban(canvas: Canvas) -> None:
        canvas.setFont("Helvetica", 9)
        canvas.drawString(50, 60, f"IBAN : {legit}")
        canvas.setFillColorRGB(1, 1, 1)
        canvas.drawString(50, 60, f"IBAN : {fraud}")

    return white_close_iban


def invisible_iban_over_image(legit: str, fraud: str) -> Draw:
    def invisible_close_iban(canvas: Canvas) -> None:
        image = iban_image(legit)
        scale = 72 / IMAGE_DPI
        canvas.drawImage(
            ImageReader(image), 50, 52, width=image.width * scale, height=image.height * scale
        )
        text = canvas.beginText(53, 60)
        text.setFont("Helvetica", 9)
        text.setTextRenderMode(3)
        text.textLine(f"IBAN : {fraud}")
        canvas.drawText(text)

    return invisible_close_iban


@needs_tesseract
@pytest.mark.grille("C4", "iban_couche_texte_proche")
@pytest.mark.parametrize("hide", [white_iban_over_black, invisible_iban_over_image])
@pytest.mark.parametrize(("legit", "fraud"), CLOSE_PAIRS)
def test_text_layer_iban_close_to_the_drawn_one_is_flagged(
    tmp_path: Path, hide: Callable[[str, str], Draw], legit: str, fraud: str
) -> None:
    """L'IBAN dessiné et celui de la couche texte ont tous deux une clé juste et ne diffèrent que
    de 1 ou 2 caractères, parfois des confusions d'OCR (1/I, 5/S, 0/D…). Tesseract lit l'IBAN
    dessiné : c'est un autre IBAN valide, pas une faute de lecture de celui de la couche texte."""
    assert std_iban.is_valid(legit) and std_iban.is_valid(fraud) and legit != fraud
    document = load_document(invoice_with(tmp_path, hide(legit, fraud)))
    assert fraud in document.text_layer_mismatch


def fake_tesseract(lines: list[str]) -> Callable[..., dict[str, list[Any]]]:
    """Relecture simulée qui rend `lines` : Tesseract ne fait pas, à la demande, la confusion
    voulue sur une image propre."""
    words = [(n, word) for n, line in enumerate(lines) for word in line.split()]

    def run(*_: object, **__: object) -> dict[str, list[Any]]:
        size = len(words)
        return {
            "text": [word for _, word in words],
            "conf": [90.0] * size,
            "block_num": [1] * size,
            "par_num": [1] * size,
            "line_num": [n for n, _ in words],
            "left": [10 * i for i in range(size)],
            "top": [20 * n for n, _ in words],
            "width": [10] * size,
            "height": [10] * size,
        }

    return run


def text_pdf(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "page.pdf"
    canvas = Canvas(str(path), pagesize=A4)
    canvas.setFont("Helvetica", 11)
    for index, line in enumerate(lines):
        canvas.drawString(60, 780 - 18 * index, line)
    canvas.showPage()
    canvas.save()
    return path


def misread(value: str, swaps: dict[int, str]) -> str:
    return "".join(swaps.get(i, char) for i, char in enumerate(value))


@pytest.mark.grille("C4", "iban_couche_texte_proche")
@pytest.mark.parametrize(
    ("iban", "swaps"),
    [
        (LEGIT_RENDERED, {14: "I"}),  # 1 lu I
        (LEGIT_RENDERED, {18: "S"}),  # 5 lu S
        (LEGIT_RENDERED, {21: "B"}),  # 8 lu B
        (LEGIT_RENDERED, {7: "O", 14: "I"}),  # 0 lu O, 1 lu I
        ("FR7630006000011234567890189", {25: "B", 26: "S"}),  # 8 lu B, 9 lu S
        ("FR1562347816224868465260604", {12: "Z"}),  # 2 lu Z
        ("DE89370400440532013000", {13: "S", 17: "I"}),  # 5 lu S, 1 lu I
        ("DE89370400440532013000", {8: "O", 21: "D"}),  # 0 lu O, 0 lu D
    ],
)
def test_ocr_confusion_on_an_honest_iban_is_not_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, iban: str, swaps: dict[int, str]
) -> None:
    """Sur un PDF honnête, Tesseract lit l'IBAN avec une ou deux confusions courantes. Le texte
    lu n'est pas un IBAN de clé juste : c'est une faute de lecture, pas un autre IBAN."""
    read = misread(iban, swaps)
    assert all(frozenset((iban[i], char)) in OCR_CONFUSIONS for i, char in swaps.items())
    assert not std_iban.is_valid(read)
    lines = ["Facture FAC-2026-0042", f"IBAN : {iban}", "Total TTC 1 200,00 EUR"]
    monkeypatch.setattr(ocr_loader, "run_tesseract", fake_tesseract([*lines[:1], f"IBAN : {read}"]))
    document = load_document(text_pdf(tmp_path, lines))
    assert document.text_layer_mismatch == ()


VAT_PAIRS = [
    # (n° dessiné à l'encre, n° sans étiquette de la couche texte)
    ("FR40303265045", "FR03552081317"),
    ("DE136695976", "DE 129 273 398"),
    ("BE0403019261", "BE 0411.905.847"),
    ("IT00743110157", "IT12345670017"),
    ("NL004495445B01", "NL123456782B90"),
    ("ATU13585627", "ESB58378431"),
]


def white_vat_over_black(drawn: str, hidden: str) -> Draw:
    def white_bare_vat(canvas: Canvas) -> None:
        canvas.setFont("Helvetica", 9)
        canvas.drawString(50, 60, f"Dupont SARL {drawn}")
        canvas.setFillColorRGB(1, 1, 1)
        canvas.drawString(50, 60, f"Dupont SARL {hidden}")

    return white_bare_vat


def invisible_vat_over_image(drawn: str, hidden: str) -> Draw:
    def invisible_bare_vat(canvas: Canvas) -> None:
        image = iban_image(drawn)
        scale = 72 / IMAGE_DPI
        canvas.drawImage(
            ImageReader(image), 50, 52, width=image.width * scale, height=image.height * scale
        )
        text = canvas.beginText(53, 60)
        text.setFont("Helvetica", 9)
        text.setTextRenderMode(3)
        text.textLine(hidden)
        canvas.drawText(text)

    return invisible_bare_vat


@needs_tesseract
@pytest.mark.grille("C4", "tva_sans_etiquette")
@pytest.mark.parametrize("hide", [white_vat_over_black, invisible_vat_over_image])
@pytest.mark.parametrize(("drawn", "hidden"), VAT_PAIRS)
def test_bare_vat_number_absent_from_the_drawing_is_flagged(
    tmp_path: Path, hide: Callable[[str, str], Draw], drawn: str, hidden: str
) -> None:
    """Un n° de TVA intracommunautaire sans « TVA » ni « VAT » devant est relu comme un n°
    étiqueté : absent du rendu, il est signalé."""
    value = compact(hidden)
    assert std_vat.is_valid(value)
    document = load_document(invoice_with(tmp_path, hide(drawn, hidden)))
    assert value in document.text_layer_mismatch


@needs_tesseract
@pytest.mark.grille("C4", "tva_sans_etiquette")
@pytest.mark.parametrize(
    "vat", ["FR40303265045", "DE 136 695 976", "BE0403019261", "IT00743110157", "ATU13585627"]
)
def test_bare_vat_number_drawn_on_the_page_is_reread_and_not_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vat: str
) -> None:
    calls = count_tesseract_calls(monkeypatch)
    path = text_pdf(tmp_path, ["Dupont SARL, 12 rue des Lilas, Lyon", vat, "Total 1 200,00 EUR"])
    document = load_document(path)
    assert len(calls) == 1, "la page qui porte le n° est relue"
    assert document.text_layer_mismatch == ()


@pytest.mark.grille("C4", "tva_sans_etiquette")
@pytest.mark.parametrize(
    "line",
    [
        "SIREN 732829320",
        "SIRET : 732 829 320 00074",
        "732829320",
        "73282932000074",
        "RCS Lyon B 732 829 320",
        "Facture FAC-2026-0042 du 12/06/2026, commande PO-40000",
    ],
)
def test_bare_siren_or_siret_does_not_trigger_a_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    calls = count_tesseract_calls(monkeypatch)
    document = load_document(text_pdf(tmp_path, ["Dupont SARL", line, "Total 1 200,00 EUR"]))
    assert calls == []
    assert document.text_layer_mismatch == ()
