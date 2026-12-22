"""Écritures et lignes de CSV exactes (GRILLE E3) : compte, libellé, débit et crédit de chaque cas.

Les montants attendus sont posés à la main, comme un comptable les saisirait.
"""

import dataclasses
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from invoice_ai import export
from invoice_ai.domain.models import Invoice
from invoice_ai.export import ExportError, ExportSettings

D = Decimal
Changes = dict[str, Any]
Entries = list[tuple[str, str, str, str]]

VALID = date(2026, 12, 11)
CHARGE, TVA, FOURNISSEUR = "607000", "445660", "401000"
ACHATS, DETTE = "Achats de marchandises", "Fournisseurs"
AVANCE = ("409100", "Fournisseurs - avances et acomptes versés")


def facture(**changes: Any) -> Invoice:
    values = {
        "invoice_number": "F-1",
        "invoice_date": date(2026, 6, 1),
        "due_date": date(2026, 7, 1),
        "currency": "EUR",
        "vendor": {"name": "Durand SAS", "vat_id": "FR00000000000"},
        "subtotal": D("100.00"),
        "tax_rate": D(20),
        "tax_amount": D("20.00"),
        "total": D("120.00"),
    }
    return Invoice.model_validate(values | changes)


def montants(subtotal: str | None, tax: str | None, total: str, **more: Any) -> Changes:
    values = {"subtotal": subtotal, "tax_amount": tax, "total": total}
    return {k: None if v is None else D(v) for k, v in values.items()} | more


def ventilation(*lines: tuple[str, str | None]) -> Changes:
    return {
        "vat_breakdown": [
            {"base": D(1), "rate": D(rate), "amount": None if amount is None else D(amount)}
            for rate, amount in lines
        ]
    }


def taux(text: str) -> str:
    return f"TVA déductible {text}"


SIMPLE: Entries = [
    (CHARGE, ACHATS, "100.00", "0.00"),
    (TVA, taux("20 %"), "20.00", "0.00"),
    (FOURNISSEUR, DETTE, "0.00", "120.00"),
]
AVOIR: Entries = [
    (CHARGE, ACHATS, "0.00", "100.00"),
    (TVA, taux("20 %"), "0.00", "20.00"),
    (FOURNISSEUR, DETTE, "120.00", "0.00"),
]

ECRITURES: list[tuple[Changes, Entries]] = [
    ({}, SIMPLE),
    ({"currency": None}, SIMPLE),
    ({"retention": D(6), "amount_due": D(114)}, SIMPLE),  # retenue de garantie : toujours due
    ({"document_type": "credit_note"}, AVOIR),  # avoir écrit en montants positifs
    (montants("-100", "-20", "-120", document_type="credit_note"), AVOIR),
    (montants("-100", "-20", "-120"), AVOIR),
    (  # sous un euro, le signe reste le bon
        montants("0.50", "0.10", "0.60", document_type="credit_note"),
        [
            (CHARGE, ACHATS, "0.00", "0.50"),
            (TVA, taux("20 %"), "0.00", "0.10"),
            (FOURNISSEUR, DETTE, "0.60", "0.00"),
        ],
    ),
    (
        {"document_type": "prepayment"},
        [(*AVANCE, "120.00", "0.00"), (FOURNISSEUR, DETTE, "0.00", "120.00")],
    ),
    (
        {"document_type": "prepayment_credit"},
        [(*AVANCE, "0.00", "120.00"), (FOURNISSEUR, DETTE, "120.00", "0.00")],
    ),
    # Une ligne de TVA par taux ; l'écart d'un centime va sur la plus grosse
    (
        montants("150", "25", "175") | ventilation(("10", "5"), ("20", "20")),
        [
            (CHARGE, ACHATS, "150.00", "0.00"),
            (TVA, taux("10 %"), "5.00", "0.00"),
            (TVA, taux("20 %"), "20.00", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "175.00"),
        ],
    ),
    (
        montants("150", "25.01", "175.01") | ventilation(("10", "5"), ("20", "20")),
        [
            (CHARGE, ACHATS, "150.00", "0.00"),
            (TVA, taux("10 %"), "5.00", "0.00"),
            (TVA, taux("20 %"), "20.01", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "175.01"),
        ],
    ),
    (
        montants("-150", "-25", "-175") | ventilation(("20", "-20"), ("10", "-5")),
        [
            (CHARGE, ACHATS, "0.00", "150.00"),
            (TVA, taux("20 %"), "0.00", "20.00"),
            (TVA, taux("10 %"), "0.00", "5.00"),
            (FOURNISSEUR, DETTE, "175.00", "0.00"),
        ],
    ),
    (
        montants("3.00", "0.50", "3.50") | ventilation(("20", "0.40"), ("10", "0.10")),
        [
            (CHARGE, ACHATS, "3.00", "0.00"),
            (TVA, taux("20 %"), "0.40", "0.00"),
            (TVA, taux("10 %"), "0.10", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "3.50"),
        ],
    ),
    (  # un taux à zéro ne s'écrit pas
        montants("100", "1", "101") | ventilation(("20", "1"), ("0", "0")),
        [
            (CHARGE, ACHATS, "100.00", "0.00"),
            (TVA, taux("20 %"), "1.00", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "101.00"),
        ],
    ),
    # Ventilation incomplète, ou qui ne donne pas la TVA lue : une seule ligne au taux lu
    (ventilation(("20", "20"), ("10", None)), SIMPLE),
    (ventilation(("20", "15"), ("10", "2")), SIMPLE),
    (
        ventilation(("10", "20")) | {"tax_rate": None},
        [
            (CHARGE, ACHATS, "100.00", "0.00"),
            (TVA, taux("10 %"), "20.00", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "120.00"),
        ],
    ),
    (
        {"tax_rate": None},
        [
            (CHARGE, ACHATS, "100.00", "0.00"),
            (TVA, taux("taux non lu"), "20.00", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "120.00"),
        ],
    ),
    (
        montants("100", "5.50", "105.50", tax_rate=D("5.50")),
        [
            (CHARGE, ACHATS, "100.00", "0.00"),
            (TVA, taux("5,5 %"), "5.50", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "105.50"),
        ],
    ),
    (  # TVA lue seulement dans la ventilation, HT non lu
        montants(None, None, "120.00") | ventilation(("20", "20")),
        SIMPLE,
    ),
    (
        montants("120", None, "120", tax_rate=None),
        [(CHARGE, ACHATS, "120.00", "0.00"), (FOURNISSEUR, DETTE, "0.00", "120.00")],
    ),
    (  # TVA d'un autre pays : dans la charge
        montants("100", "19", "119", tax_rate=D(19), vendor={"name": "X", "vat_id": "DE136695976"}),
        [(CHARGE, ACHATS, "119.00", "0.00"), (FOURNISSEUR, DETTE, "0.00", "119.00")],
    ),
    # Écart d'arrondi : charge s'il est positif, produit s'il est négatif
    (
        {"total": D("120.01")},
        [
            *SIMPLE[:2],
            ("658000", "Écarts d'arrondi", "0.01", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "120.01"),
        ],
    ),
    (
        {"total": D("119.99")},
        [
            *SIMPLE[:2],
            ("758000", "Écarts d'arrondi", "0.00", "0.01"),
            (FOURNISSEUR, DETTE, "0.00", "119.99"),
        ],
    ),
    # Débours, port après le sous-total
    (
        {"total": D("130.00"), "disbursements": D("10.00")},
        [
            *SIMPLE[:2],
            (CHARGE, "Débours (hors TVA)", "10.00", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "130.00"),
        ],
    ),
    (
        montants("0.50", "0.10", "0.90", disbursements=D("0.30")),
        [
            (CHARGE, ACHATS, "0.50", "0.00"),
            (TVA, taux("20 %"), "0.10", "0.00"),
            (CHARGE, "Débours (hors TVA)", "0.30", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "0.90"),
        ],
    ),
    (
        montants("-100", "-20", "-130", disbursements=D(10)),
        [
            *AVOIR[:2],
            (CHARGE, "Débours (hors TVA)", "0.00", "10.00"),
            (FOURNISSEUR, DETTE, "130.00", "0.00"),
        ],
    ),
    (
        montants("100", "21", "126", charges=D(5)),
        [
            (CHARGE, ACHATS, "105.00", "0.00"),
            (TVA, taux("20 %"), "21.00", "0.00"),
            (FOURNISSEUR, DETTE, "0.00", "126.00"),
        ],
    ),
    # Acompte déduit : il solde le 409 ; une facture déjà payée garde sa dette au 401
    (
        {"prepaid": D(30), "refers_to": "F-0"},
        [*SIMPLE[:2], (*AVANCE, "0.00", "30.00"), (FOURNISSEUR, DETTE, "0.00", "90.00")],
    ),
    (
        montants("0.50", "0.10", "0.60", prepaid=D("0.20")),
        [
            (CHARGE, ACHATS, "0.50", "0.00"),
            (TVA, taux("20 %"), "0.10", "0.00"),
            (*AVANCE, "0.00", "0.20"),
            (FOURNISSEUR, DETTE, "0.00", "0.40"),
        ],
    ),
    ({"prepaid": D(120)}, SIMPLE),
    ({"prepaid": D(120), "refers_to": "F-0"}, [*SIMPLE[:2], (*AVANCE, "0.00", "120.00")]),
    (
        montants("-100", "-20", "-120", prepaid=D(30)),
        [*AVOIR[:2], (*AVANCE, "30.00", "0.00"), (FOURNISSEUR, DETTE, "90.00", "0.00")],
    ),
]


@pytest.mark.parametrize(("changes", "expected"), ECRITURES)
def test_entries_are_exactly_these(changes: Changes, expected: Entries) -> None:
    inv = facture(**changes)
    entries = export.purchase_entries(7, inv, ExportSettings(), 1, VALID)
    assert [(e.account, e.account_label, str(e.debit), str(e.credit)) for e in entries] == expected
    assert sum(e.debit for e in entries) == sum(e.credit for e in entries)
    for entry in entries:
        supplier = entry.account == FOURNISSEUR
        assert entry.label == f"{inv.vendor.name} F-1"
        assert entry.auxiliary_label == (inv.vendor.name if supplier else "")
        auxiliary = {"Durand SAS": "FDURANDSAS", "X": "FX"}[inv.vendor.name or ""]
        assert entry.auxiliary == (auxiliary if supplier else "")


REFUS = [
    ({"total": None}, "facture F-1 : montant manquant (TTC)"),
    ({"document_type": "other"}, "document F-1 : pas une facture (pro forma, devis)"),
    (
        {"reverse_charge": True},
        "facture F-1 : autoliquidation, TVA due (4452 et 445662) à saisir à la main",
    ),
    ({"currency": "USD"}, "facture F-1 : devise USD, conversion en euros non gérée"),
    ({"total": D("120.03")}, "facture F-1 : HT + TVA ≠ TTC, écriture déséquilibrée"),
]


@pytest.mark.parametrize(("changes", "message"), REFUS)
def test_an_unsafe_entry_is_refused(changes: Changes, message: str) -> None:
    with pytest.raises(ExportError) as error:
        export.purchase_entries(7, facture(**changes), ExportSettings(), 1, VALID)
    assert str(error.value) == message
    rows = [(7, facture(**changes)), (8, facture())]
    assert export.exportable(rows, ExportSettings(), VALID) == ([(8, facture())], [message])


A_LA_MAIN = {
    "deposit_deducted_in_lines": "acompte déduit avant TVA",
    "document_type_unconfirmed": "type du titre différent du type lu",
    "deposit_unread": "acompte sur la page non lu",
    "deposit_invoice_probable": "facture d'acompte probable",
    "prepayment_with_deduction": "facture de solde probable lue comme acompte",
    "reverse_charge_unread": "autoliquidation sur la page non lue",
    "reverse_charge_possible": "autoliquidation probable",
    "correction_unread": "facture rectificative sans facture d'origine",
    "credit_note_as_deposit": "avoir déduit lu comme acompte",
}


def test_entries_to_type_by_hand_are_set_aside_with_their_reason() -> None:
    assert set(export.MANUAL_ENTRY) == set(A_LA_MAIN)
    rows = [(1, facture()), (2, facture(invoice_number="F-2"))]
    settings = ExportSettings()
    for code, reason in A_LA_MAIN.items():
        kept, rejected = export.exportable(rows, settings, VALID, {2: {code, "date_too_old"}})
        assert kept == rows[:1]
        assert rejected == [f"facture F-2 : {reason} ; écriture à saisir à la main"]
    both = {2: {"deposit_unread", "correction_unread"}}
    assert export.exportable(rows, settings, VALID, both)[1] == [
        "facture F-2 : acompte sur la page non lu, facture rectificative sans facture d'origine ; "
        "écriture à saisir à la main"
    ]
    assert export.exportable(rows, settings, VALID, {2: {"date_too_old"}}) == (rows, [])


LIGNES = [
    # (changements, type, ht, taux, tva, ttc)
    ({}, "facture;100,00;20,00;20,00;120,00"),
    ({"document_type": "invoice"}, "facture;100,00;20,00;20,00;120,00"),
    ({"document_type": "credit_note"}, "avoir;-100,00;20,00;-20,00;-120,00"),
    (montants("-100", "-20", "-120"), "avoir;-100,00;20,00;-20,00;-120,00"),
    (montants("0.50", "0.10", "0.60"), "facture;0,50;20,00;0,10;0,60"),
    ({"document_type": "prepayment"}, "acompte;;20,00;;120,00"),
    ({"document_type": "prepayment_credit"}, "avoir d'acompte;;20,00;;-120,00"),
    ({"document_type": "other"}, "autre;100,00;20,00;20,00;120,00"),
    # Écriture impossible : les montants de la facture, tels quels
    ({"total": D(130)}, "facture;100,00;20,00;20,00;130,00"),
    ({"total": None}, "facture;100,00;20,00;20,00;"),
    ({"total": None, "subtotal": None}, "facture;;20,00;20,00;"),
    ({"reverse_charge": True, "tax_amount": None}, "facture;100,00;20,00;;120,00"),
    ({"reverse_charge": True, "subtotal": None}, "facture;100,00;20,00;20,00;120,00"),
    (
        {"reverse_charge": True, "subtotal": None, "disbursements": D(10)},
        "facture;90,00;20,00;20,00;120,00",
    ),
    ({"reverse_charge": True, "subtotal": None, "tax_amount": None}, "facture;;20,00;;120,00"),
    (
        {"reverse_charge": True, "tax_amount": None} | ventilation(("20", "20")),
        "facture;100,00;20,00;20,00;120,00",
    ),
    (  # TVA d'un autre pays : dans la charge
        montants("100", "19", "119", tax_rate=D(19), vendor={"name": "X", "vat_id": "DE136695976"}),
        "facture;119,00;19,00;0,00;119,00",
    ),
]


@pytest.mark.parametrize(("changes", "expected"), LIGNES)
def test_csv_line_is_exactly_this(changes: Changes, expected: str) -> None:
    columns = ("type", "ht", "taux", "tva", "ttc")
    text = export.csv_text([(7, facture(**changes))], columns)
    assert text == f"type;ht;taux;tva;ttc\n{expected}\n"


def test_every_other_csv_column() -> None:
    inv = facture(
        vendor={"name": "Durand, Paris", "vat_id": "FR1", "iban": "FR2"},
        refers_to="F-0",
        prepaid=D(30),
        retention=D(5),
        amount_due=D(89),
        disbursements=D(4),
    )
    columns = [c for c in export.CSV_COLUMNS if c not in ("type", "ht", "taux", "tva", "ttc")]
    header, line = export.csv_text([(7, inv)], columns, separator=",", decimal=".").splitlines()
    assert header == (
        "id,numero,date,echeance,fournisseur,tva_fournisseur,iban,devise,facture_origine,acompte,"
        "retenue,net_a_payer,debours"
    )
    assert line == (
        '7,F-1,2026-06-01,2026-07-01,"Durand, Paris",FR1,FR2,EUR,F-0,30.00,5.00,89.00,4.00'
    )
    assert export.csv_text([(7, Invoice())], ("id", "numero", "date", "type")) == (
        "id;numero;date;type\n7;;;facture\n"
    )


@pytest.mark.parametrize(
    ("name", "cell"),
    [
        ("A\r\nB", "A  B"),
        ("+33 1", "'+33 1"),
        ("-12,50", "-12,50"),
        ("-12,50 €", "'-12,50 €"),
        ("@x", "'@x"),
        ('Le "Bon" coin', '"Le ""Bon"" coin"'),
        ("a;b", '"a;b"'),
    ],
)
def test_csv_cell_is_safe_in_a_spreadsheet(name: str, cell: str) -> None:
    text = export.csv_text([(7, facture(vendor={"name": name}))], ("fournisseur",))
    assert text == f"fournisseur\n{cell}\n"


def test_unknown_columns_are_all_named() -> None:
    with pytest.raises(ExportError) as error:
        export.csv_text([], ("numero", "secret", "mot"))
    assert str(error.value).startswith("colonne inconnue : secret, mot (connues : ('id', 'numero',")


def test_settings_and_entries_cannot_change_during_an_export() -> None:
    settings = ExportSettings()
    [first, *_] = export.purchase_entries(7, facture(), settings, 1, VALID)
    for frozen, name in ((settings, "journal_code"), (first, "account")):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(frozen, name, "X")
