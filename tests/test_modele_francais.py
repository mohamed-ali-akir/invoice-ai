"""Modèle de facture français (GRILLE A2) : ventilation de TVA, avoirs, acomptes, SIREN/SIRET,
remise globale, mentions légales et mentions de la réforme, ancrage des nouveaux champs."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_ai.domain.decision import decide
from invoice_ai.domain.grounding import ground, grounding_issues
from invoice_ai.domain.models import (
    Invoice,
    Issue,
    LineItem,
    Party,
    RawInvoice,
    RawParty,
    RawVatLine,
)
from invoice_ai.domain.normalize import document_type, normalize, operation_category, vat_on_debits
from invoice_ai.domain.rules import RuleContext, validate
from invoice_ai.einvoice import _unit_price, embedded_xml, read_einvoice, read_xml_file
from invoice_ai.export import ExportSettings, purchase_entries
from tests.einvoice_samples import Sample, cii_xml
from tests.test_grounding import doc_of

CTX = RuleContext(today=date(2026, 6, 15))
OFFICIELS = Path(__file__).parent / "fixtures" / "officiels"


def french(**changes: object) -> Invoice:
    """Facture française complète : deux taux, toutes les mentions, aucune anomalie."""
    base = Invoice(
        language="fr",
        document_type="invoice",
        invoice_number="FA-2026-0042",
        invoice_date=date(2026, 6, 1),
        due_date=date(2026, 7, 1),
        currency="EUR",
        vendor=Party(
            name="Durand SAS",
            vat_id="FR40303265045",
            iban="FR1420041010050500013M02606",
            siren="303265045",
            siret="30326504500011",
            rcs="RCS Lyon 303 265 045",
        ),
        customer=Party(name="Client SA", vat_id="FR83404833048", siren="404833048"),
        subtotal=Decimal("300.00"),
        tax_amount=Decimal("50.00"),
        total=Decimal("350.00"),
        vat_breakdown=[
            {"base": Decimal("200.00"), "rate": Decimal(20), "amount": Decimal("40.00")},
            {"base": Decimal("100.00"), "rate": Decimal(10), "amount": Decimal("10.00")},
        ],
        line_items=[
            LineItem(
                description="a", quantity=Decimal(2), unit_price=Decimal(100), amount=Decimal(200)
            ),
            LineItem(
                description="b", quantity=Decimal(1), unit_price=Decimal(110), amount=Decimal(110)
            ),
        ],
        discount=Decimal("10.00"),
        late_penalty="taux BCE majoré de 10 points",
        early_payment_discount="pas d'escompte",
        recovery_fee=Decimal(40),
        operation_category="mixed",
        delivery_address="12 rue des Lilas, 69003 Lyon",
    )
    return Invoice.model_validate(base.model_dump() | changes)


def codes(issues: list[Issue]) -> set[tuple[str, str | None]]:
    return {(i.code, i.field) for i in issues}


def test_complete_french_invoice_raises_nothing() -> None:
    issues = validate(french(), CTX)
    assert issues == []
    assert decide(issues).status == "approved"


# --- Ventilation de TVA par taux -------------------------------------------------------------


@pytest.mark.grille("A2", "tva_multi_taux")
def test_vat_breakdown_is_read_and_normalized_per_rate() -> None:
    raw = RawInvoice(
        total="350,00",
        vat_breakdown=[
            RawVatLine(base="200,00", rate="20 %", amount="40,00"),
            RawVatLine(base="100,00", rate="10 %", amount="10,00"),
        ],
    )
    inv = normalize(raw).invoice
    assert [(v.base, v.rate, v.amount) for v in inv.vat_breakdown] == [
        (Decimal("200.00"), Decimal(20), Decimal("40.00")),
        (Decimal("100.00"), Decimal(10), Decimal("10.00")),
    ]


@pytest.mark.grille("A2", "tva_multi_taux")
def test_unreadable_rate_in_breakdown_is_reported_on_its_line() -> None:
    raw = RawInvoice(vat_breakdown=[RawVatLine(base="100,00", rate="vingt", amount="20,00")])
    issues = normalize(raw).issues
    assert ("unparseable_rate", "vat_breakdown.0.rate") in codes(issues)


@pytest.mark.grille("A2", "tva_multi_taux")
def test_official_examples_give_one_line_per_rate() -> None:
    ubl = read_einvoice(read_xml_file(OFFICIELS / "ubl-tc434-example3.xml")).invoice
    assert [(v.rate, v.amount) for v in ubl.vat_breakdown] == [
        (Decimal(25), Decimal("225.00")),
        (Decimal(10), Decimal("80.00")),
    ]
    data = embedded_xml(OFFICIELS / "Facture_FR_BASICWL.pdf")
    assert data is not None
    fnfe = read_einvoice(data).invoice
    assert [v.rate for v in fnfe.vat_breakdown] == [Decimal("20.00"), Decimal("5.50")]


@pytest.mark.grille("A2", "tva_multi_taux")
def test_export_books_one_vat_line_per_rate() -> None:
    entries = purchase_entries(1, french(), ExportSettings(), 1, date(2026, 6, 15))
    vat = [(e.account_label, e.debit) for e in entries if e.account == "445660"]
    assert vat == [
        ("TVA déductible 20 %", Decimal("40.00")),
        ("TVA déductible 10 %", Decimal("10.00")),
    ]
    assert sum(e.debit for e in entries) == sum(e.credit for e in entries)


# --- Règles par taux --------------------------------------------------------------------------


@pytest.mark.grille("A2", "regles_par_taux")
def test_wrong_amount_for_one_rate_is_an_error_on_that_line() -> None:
    inv = french(
        vat_breakdown=[
            {"base": Decimal(200), "rate": Decimal(20), "amount": Decimal(45)},
            {"base": Decimal(100), "rate": Decimal(10), "amount": Decimal(5)},
        ]
    )
    found = codes(validate(inv, CTX))
    assert ("vat_breakdown_mismatch", "vat_breakdown.0.amount") in found
    assert ("vat_breakdown_mismatch", "vat_breakdown.1.amount") in found
    assert (
        "vat_breakdown_mismatch",
        "tax_amount",
    ) not in found  # 45 + 5 = 50 : la somme tombe juste


@pytest.mark.grille("A2", "regles_par_taux")
def test_bases_and_amounts_must_add_up_to_subtotal_and_tax() -> None:
    inv = french(
        vat_breakdown=[
            {"base": Decimal(200), "rate": Decimal(20), "amount": Decimal(40)},
            {"base": Decimal(90), "rate": Decimal(10), "amount": Decimal(9)},
        ]
    )
    found = codes(validate(inv, CTX))
    assert ("vat_breakdown_mismatch", "subtotal") in found
    assert ("vat_breakdown_mismatch", "tax_amount") in found
    assert decide(validate(inv, CTX)).status != "approved"


@pytest.mark.grille("A2", "regles_par_taux")
def test_illegal_rate_inside_breakdown_is_flagged() -> None:
    inv = french(
        vat_breakdown=[
            {"base": Decimal(200), "rate": Decimal(20), "amount": Decimal(40)},
            {"base": Decimal(100), "rate": Decimal(10), "amount": Decimal(10)},
            {"base": Decimal(0), "rate": Decimal(7), "amount": Decimal(0)},
        ]
    )
    assert ("unusual_vat_rate", "vat_breakdown.2.rate") in codes(validate(inv, CTX))


# --- Avoirs et référence à la facture d'origine ---------------------------------------------


@pytest.mark.grille("A2", "avoir_refers_to")
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("FACTURE", "invoice"),
        ("Avoir n° AV-12", "credit_note"),
        ("Facture d'avoir", "credit_note"),
        ("Credit note", "credit_note"),
        ("Facture d'acompte", "prepayment"),
        ("Deposit invoice", "prepayment"),
        ("Bon de livraison", "other"),
        (None, None),
    ],
)
def test_document_type_from_title(title: str | None, expected: str | None) -> None:
    assert document_type(title) == expected


@pytest.mark.grille("A2", "avoir_refers_to")
def test_credit_note_without_reference_goes_to_review() -> None:
    inv = french(document_type="credit_note", refers_to=None)
    issues = validate(inv, CTX)
    assert ("credit_note_without_reference", "refers_to") in codes(issues)
    assert decide(issues).status == "needs_review"
    with_reference = validate(french(document_type="credit_note", refers_to="FA-2026-0001"), CTX)
    assert codes(with_reference) == {("credit_note", None)}


@pytest.mark.grille("A2", "avoir_refers_to")
def test_credit_note_with_positive_amounts_is_booked_the_other_way() -> None:
    invoice = purchase_entries(1, french(), ExportSettings(), 1, date(2026, 6, 15))
    credit = purchase_entries(
        1,
        french(document_type="credit_note", refers_to="FA-1"),
        ExportSettings(),
        1,
        date(2026, 6, 15),
    )
    assert [(e.debit, e.credit) for e in credit] == [(e.credit, e.debit) for e in invoice]
    assert ("non_positive_total", "total") not in codes(
        validate(french(document_type="credit_note"), CTX)
    )


@pytest.mark.grille("A2", "avoir_refers_to")
def test_xml_credit_note_reads_type_and_preceding_invoice() -> None:
    xml = cii_xml(Sample(type_code="381")).replace(
        b"</ram:ApplicableHeaderTradeSettlement>",
        b"<ram:InvoiceReferencedDocument><ram:IssuerAssignedID>FA-2025-0099</ram:IssuerAssignedID>"
        b"</ram:InvoiceReferencedDocument></ram:ApplicableHeaderTradeSettlement>",
    )
    inv = read_einvoice(xml).invoice
    assert inv.document_type == "credit_note"
    assert inv.refers_to == "FA-2025-0099"


# --- Acomptes et net à payer ------------------------------------------------------------------


@pytest.mark.grille("A2", "acompte_net_a_payer")
def test_amount_due_is_total_minus_deposits() -> None:
    assert validate(french(prepaid=Decimal(100), amount_due=Decimal(250)), CTX) == []
    wrong = validate(french(prepaid=Decimal(100), amount_due=Decimal(350)), CTX)
    assert ("amount_due_mismatch", "amount_due") in codes(wrong)
    assert decide(wrong).status != "approved"


@pytest.mark.grille("A2", "acompte_net_a_payer")
def test_amount_due_without_deposit_equals_total() -> None:
    assert validate(french(amount_due=Decimal(350)), CTX) == []
    assert ("amount_due_mismatch", "amount_due") in codes(
        validate(french(amount_due=Decimal(300)), CTX)
    )


@pytest.mark.grille("A2", "acompte_net_a_payer")
def test_official_fnfe_invoice_has_consistent_deposit() -> None:
    data = embedded_xml(OFFICIELS / "Facture_FR_BASICWL.pdf")
    assert data is not None
    inv = read_einvoice(data).invoice
    assert (inv.total, inv.prepaid, inv.amount_due) == (
        Decimal("671.15"),
        Decimal("201.00"),
        Decimal("470.15"),
    )
    assert ("amount_due_mismatch", "amount_due") not in codes(validate(inv, CTX))


# --- SIREN et SIRET ---------------------------------------------------------------------------


@pytest.mark.grille("A2", "siren_siret_luhn")
@pytest.mark.parametrize(
    ("party", "expected"),
    [
        ({"siren": "303265046"}, ("invalid_siren", "vendor.siren")),
        ({"siren": "30326504"}, ("invalid_siren", "vendor.siren")),
        ({"siret": "30326504500012"}, ("invalid_siret", "vendor.siret")),
        ({"siret": "40483304800014"}, ("siren_siret_mismatch", "vendor.siret")),
        (
            {"siren": "404833048", "siret": "40483304800014", "rcs": "RCS Paris"},
            ("vat_siren_mismatch", "vendor.vat_id"),
        ),
    ],
)
def test_company_identifiers_are_checked(party: dict[str, str], expected: tuple[str, str]) -> None:
    vendor = french().vendor.model_copy(update=party)
    assert expected in codes(validate(french(vendor=vendor), CTX))


@pytest.mark.grille("A2", "siren_siret_luhn")
def test_la_poste_siret_follows_its_own_key() -> None:
    for siret in ("35600000000048", "35600000049837"):  # siège (Luhn), établissement (somme)
        vendor = Party(name="La Poste", siren="356000000", siret=siret, rcs="RCS Paris")
        found = codes(validate(french(vendor=vendor), CTX))
        assert not {c for c, _ in found} & {"invalid_siren", "invalid_siret"}, siret
    vendor = Party(name="La Poste", siren="356000000", siret="35600000049838", rcs="RCS Paris")
    assert ("invalid_siret", "vendor.siret") in codes(validate(french(vendor=vendor), CTX))


@pytest.mark.grille("A2", "siren_siret_luhn")
def test_identifiers_are_compacted_and_read_from_xml() -> None:
    raw = RawInvoice(vendor=RawParty(siren="303 265 045", siret="303 265 045 00011"))
    inv = normalize(raw).invoice
    assert (inv.vendor.siren, inv.vendor.siret) == ("303265045", "30326504500011")
    data = embedded_xml(OFFICIELS / "Facture_FR_BASICWL.pdf")
    assert data is not None
    fnfe = read_einvoice(data).invoice
    # Le schéma déclare un SIREN (0002) mais la valeur a 14 chiffres : c'est un SIRET.
    assert (fnfe.vendor.siren, fnfe.vendor.siret) == ("999999998", "99999999800010")


# --- Remise globale ---------------------------------------------------------------------------


@pytest.mark.grille("A2", "remise_globale")
def test_global_discount_and_charges_close_the_gap_between_lines_and_subtotal() -> None:
    assert validate(french(), CTX) == []  # 310 − 10 = 300
    found = codes(validate(french(discount=None), CTX))
    assert ("line_sum_mismatch", "subtotal") in found
    with_charges = french(discount=Decimal(20), charges=Decimal(10))
    assert ("line_sum_mismatch", "subtotal") not in codes(validate(with_charges, CTX))


@pytest.mark.grille("A2", "remise_globale")
def test_official_cii_charge_is_read() -> None:
    inv = read_einvoice(read_xml_file(OFFICIELS / "CII_example3.xml")).invoice
    assert inv.charges == Decimal(100)
    assert ("line_sum_mismatch", "subtotal") not in codes(validate(inv, CTX))


def test_unit_price_is_brought_back_to_one_unit() -> None:
    assert Decimal(_unit_price("800.00", "2") or "") == Decimal(400)
    assert _unit_price("800.00", "1") == "800.00"
    assert _unit_price("800.00", None) == "800.00"


# --- Mentions légales -------------------------------------------------------------------------


@pytest.mark.grille("A2", "mentions_legales")
def test_missing_legal_mentions_are_listed_without_blocking() -> None:
    inv = french(
        vendor=french().vendor.model_copy(update={"rcs": None}),
        late_penalty=None,
        recovery_fee=None,
        early_payment_discount=None,
    )
    issues = validate(inv, CTX)
    (issue,) = [i for i in issues if i.code == "missing_legal_mention"]
    assert issue.severity == "info"
    for word in ("RCS", "pénalités de retard", "indemnité forfaitaire", "escompte"):
        assert word in issue.message
    assert decide(issues).status == "approved"


@pytest.mark.grille("A2", "mentions_legales")
def test_recovery_fee_other_than_40_euros_is_a_warning() -> None:
    issues = validate(french(recovery_fee=Decimal(50)), CTX)
    assert ("recovery_fee_not_40", "recovery_fee") in codes(issues)
    assert decide(issues).status == "needs_review"


@pytest.mark.grille("A2", "mentions_legales")
def test_foreign_vendor_is_not_held_to_french_mentions() -> None:
    vendor = Party(name="Acme GmbH", vat_id="DE136695976")
    inv = french(vendor=vendor, late_penalty=None, recovery_fee=None, operation_category=None)
    found = {c for c, _ in codes(validate(inv, CTX))}
    assert not found & {"missing_legal_mention", "missing_reform_mention"}


# --- Mentions de la réforme -------------------------------------------------------------------


@pytest.mark.grille("A2", "mentions_reforme")
def test_missing_reform_mentions_are_listed() -> None:
    inv = french(
        customer=Party(name="Client SA", vat_id="FR83404833048"),
        operation_category="goods",
        delivery_address=None,
    )
    (issue,) = [i for i in validate(inv, CTX) if i.code == "missing_reform_mention"]
    assert "SIREN du client" in issue.message
    assert "adresse de livraison" in issue.message
    services = french(operation_category="services", delivery_address=None)
    assert "missing_reform_mention" not in {i.code for i in validate(services, CTX)}


@pytest.mark.grille("A2", "mentions_reforme")
def test_vat_on_debits_for_goods_is_a_warning() -> None:
    goods = validate(french(operation_category="goods", vat_on_debits=True), CTX)
    assert ("vat_on_debits_goods", "vat_on_debits") in codes(goods)
    services = validate(french(operation_category="services", vat_on_debits=True), CTX)
    assert ("vat_on_debits_goods", "vat_on_debits") not in codes(services)


@pytest.mark.grille("A2", "mentions_reforme")
@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("Prestation de services", "services"),
        ("Livraison de biens", "goods"),
        ("Opération mixte", "mixed"),
        ("Biens et services", "mixed"),
        ("Divers", None),
    ],
)
def test_operation_category_from_text(text: str, category: str | None) -> None:
    assert operation_category(text) == category


@pytest.mark.grille("A2", "mentions_reforme")
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Option pour le paiement de la taxe d'après les débits", True),
        ("TVA acquittée sur les débits", True),
        ("Pas d'option pour la TVA sur les débits", False),
        ("TVA sur les encaissements", None),
        (None, None),
    ],
)
def test_vat_on_debits_from_text(text: str | None, expected: bool | None) -> None:
    assert vat_on_debits(text) is expected


@pytest.mark.grille("A2", "mentions_reforme")
def test_official_fnfe_invoice_reads_customer_siren() -> None:
    data = embedded_xml(OFFICIELS / "Facture_FR_BASICWL.pdf")
    assert data is not None
    inv = read_einvoice(data).invoice
    assert (inv.customer.siren, inv.customer.siret) == ("787878784", "78787878400035")


# --- Ancrage des nouveaux champs --------------------------------------------------------------


RAW = RawInvoice(
    vendor=RawParty(siren="303265045", siret="30326504500011"),
    customer=RawParty(siren="404833048"),
    refers_to="FA-0001",
    prepaid="100,00",
    amount_due="250,00",
    vat_breakdown=[RawVatLine(base="200,00", rate="20 %", amount="40,00")],
)


@pytest.mark.grille("A2", "ancrage_nouveaux_champs")
def test_new_fields_are_grounded_when_present() -> None:
    text = "303265045\n30326504500011\n404833048\nFA-0001\n100,00\n250,00\n200,00 40,00"
    issues = grounding_issues(ground(RAW, doc_of(text)))
    assert issues == []


@pytest.mark.grille("A2", "ancrage_nouveaux_champs")
def test_invented_new_fields_are_flagged() -> None:
    issues = grounding_issues(ground(RAW, doc_of("rien de tout cela")))
    assert {i.field for i in issues} == {
        "vendor.siren",
        "vendor.siret",
        "customer.siren",
        "refers_to",
        "prepaid",
        "amount_due",
        "vat_breakdown.0.base",
        "vat_breakdown.0.amount",
    }
    assert {i.code for i in issues} == {"not_grounded"}
