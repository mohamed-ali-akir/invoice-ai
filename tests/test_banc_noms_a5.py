"""Bancs de la relecture A5 : noms (client tolérant, fournisseur strict), n° de bon de commande
délimité dans une référence, montants des fichiers importés. Chaque cas passe par l'import HTTP
et par les règles telles que le travailleur les applique."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from invoice_ai.domain.circuit import Company
from invoice_ai.domain.models import Invoice, Party
from invoice_ai.domain.rules import RuleContext, validate
from tests.test_api import REF
from tests.test_validation_a5 import (
    Env,
    fr_iban,
    import_orders,
    import_vendors,
    make_env,
    rule_codes,
    siren,
)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


S1, S2 = siren("71234567"), siren("81234567")
I1 = fr_iban("40004000031234567890143")
BANK_ERRORS = {"iban_changed", "iban_of_other_vendor", "iban_like_other_vendor"}

EQUAL = [
    ("Boulangerie Durand SARL", "SARL Boulangerie Durand"),
    ("Ets Martin", "Martin SAS"),
    ("Dupont & Fils", "Dupont et Fils"),
    ("Société Générale du Bâtiment", "Societe Generale du Batiment"),
    ("Martin SARL", "S.A.R.L. Martin"),
    ("Martin S.A.S.", "Ets Martin"),
    ("Martin Œuvres", "Martin Oeuvres"),
]
SAME_SIREN_LONGER_NAME = [
    ("Martin", "Martin Informatique"),
    ("Durand SARL", "Boulangerie Durand"),
    ("Leroy Merlin", "Leroy Merlin France"),
    ("Orange SA", "Orange"),
]
DIFFERENT = [
    ("Martin", "Martin Informatique"),
    ("Garage Martin", "Martin"),
    ("Dupont Frères", "Dupont"),
    ("Total Energies", "Total"),
    ("La Poste", "Poste Immo"),
]


# --- (b) Identité d'un fournisseur : ensembles de mots significatifs égaux ----------------------


def bank_codes(env: Env, imported: str, printed: str, vendor_siren: str | None) -> set[str]:
    """Fournisseur importé `imported` (SIREN S1, IBAN I1) ; facture `printed` à l'IBAN I1."""
    response = import_vendors(env.client, f"nom;siren;tva;iban\n{imported};{S1};;{I1}\n")
    assert response.status_code == 200, response.text
    invoice = Invoice(
        vendor=Party(name=printed, siren=vendor_siren, iban=I1), total=Decimal("10.00")
    )
    return rule_codes(env.store, invoice) & (BANK_ERRORS | {"new_vendor_iban"})


@pytest.mark.parametrize(("imported", "printed"), EQUAL + [(b, a) for a, b in EQUAL])
def test_same_vendor_written_differently_keeps_its_imported_iban(
    env: Env,
    imported: str,
    printed: str,
) -> None:
    assert bank_codes(env, imported, printed, S1) == set()


@pytest.mark.parametrize("vendor_siren", [S2, None])
@pytest.mark.parametrize(("imported", "printed"), DIFFERENT + [(b, a) for a, b in DIFFERENT])
def test_another_vendor_name_does_not_borrow_the_imported_iban(
    env: Env,
    imported: str,
    printed: str,
    vendor_siren: str | None,
) -> None:
    assert "iban_of_other_vendor" in bank_codes(env, imported, printed, vendor_siren)


@pytest.mark.parametrize(
    ("imported", "printed"),
    SAME_SIREN_LONGER_NAME + [(b, a) for a, b in SAME_SIREN_LONGER_NAME],
)
def test_same_siren_with_a_longer_or_shorter_name_keeps_its_imported_iban(
    env: Env,
    imported: str,
    printed: str,
) -> None:
    assert bank_codes(env, imported, printed, S1) == set()


def test_same_siren_with_an_unrelated_name_is_still_a_bank_signal(env: Env) -> None:
    assert bank_codes(env, "Acme", "Etablissements Durand", S1) & BANK_ERRORS


@pytest.mark.parametrize("vendor_siren", [S2, None])
def test_martin_informatique_paid_on_the_account_of_martin_is_a_fraud_sign(
    env: Env,
    vendor_siren: str | None,
) -> None:
    codes = bank_codes(env, "Martin", "Martin Informatique", vendor_siren)
    assert "iban_of_other_vendor" in codes


def test_a_non_latin_vendor_name_never_proves_an_identity(env: Env) -> None:
    assert "iban_of_other_vendor" in bank_codes(env, "株式会社 東京", "株式会社 東京", None)


# --- (a) Nom du client : inclusion tolérée, aucun mot latin = pas de conclusion -----------------


def mismatch(printed: str, company: str) -> bool:
    context = RuleContext(today=REF, company=Company(siren=S1, name=company))
    invoice = Invoice(customer=Party(name=printed), total=Decimal("10.00"))
    return "customer_name_mismatch" in {i.code for i in validate(invoice, context)}


@pytest.mark.parametrize(
    ("printed", "company"),
    EQUAL
    + [(b, a) for a, b in EQUAL]
    + [("Martin", "Martin Informatique"), ("Total Energies", "Total")]
    + [("株式会社", "Acme France"), ("Acme France", "株式会社"), ("SARL", "Acme")]
    + [("E.D.F.", "EDF"), ("EDF", "E.D.F.")],
)
def test_customer_name_is_tolerant(printed: str, company: str) -> None:
    assert not mismatch(printed, company)


@pytest.mark.parametrize(
    ("printed", "company"), [("Garage Lefèvre", "Boulangerie Durand"), ("La Poste", "Acme")]
)
def test_another_customer_name_is_flagged(printed: str, company: str) -> None:
    assert mismatch(printed, company)


# --- Banc 2 : n° de bon de commande délimité ------------------------------------------------


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("BC-002", set()),
        ("PO BC-002", set()),
        ("BC-002 / lot 2", set()),
        ("Commande n° BC-002", set()),
        ("BC-0025", {"po_unknown"}),
        ("BC-00299", {"po_unknown"}),
        ("BC-0021", {"po_unknown"}),
        ("100234567", {"po_unknown"}),
        ("X100234", {"po_unknown"}),
    ],
)
def test_order_number_must_stand_alone_in_the_reference(
    env: Env,
    reference: str,
    expected: set[str],
) -> None:
    assert (
        import_orders(env.client, "numero;montant_ttc\nBC-002;500\n100234;80\n").status_code == 200
    )
    invoice = Invoice(purchase_order=reference, total=Decimal("500.00"))
    codes = rule_codes(env.store, invoice) & {"po_unknown", "po_amount_mismatch", "po_partial"}
    assert codes == expected


# --- Banc 3 : montants -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "value"),
    [
        ("1 200,50", "1200.50"),
        ("1200.5", "1200.5"),
        ("1,200.50", "1200.50"),
        ("1.200,50", "1200.50"),
        ("-1.200,00", "-1200.00"),
        ("12,00 €", "12.00"),
        ("€12", "12"),
        ("1 234,56", "1234.56"),
        ("1.234.567", "1234567"),
        ("1,234,567", "1234567"),
        ("12 EUR", "12"),
        ("0,125", "0.125"),
    ],
)
def test_usual_amounts_are_read(env: Env, amount: str, value: str) -> None:
    response = import_orders(env.client, f'numero;montant_ttc\nBC-1;"{amount}"\n')
    assert response.status_code == 200, response.text
    order = env.store.purchase_order("BC-1")
    assert order is not None and order.amount == Decimal(value)


@pytest.mark.parametrize("amount", ["1.200", "1,200", "12.345", "-1.200"])
def test_a_single_separator_before_three_digits_is_ambiguous(env: Env, amount: str) -> None:
    response = import_orders(env.client, f'numero;montant_ttc\nBC-1;"{amount}"\n')
    assert response.status_code == 422
    assert "ambigu, écrire 1200,00" in response.json()["detail"]


@pytest.mark.parametrize("amount", ["1_000", "1e5", "-0", "12 USD", "€", "1.2.3"])
def test_other_odd_amounts_are_refused(env: Env, amount: str) -> None:
    response = import_orders(env.client, f'numero;montant_ttc\nBC-1;"{amount}"\n')
    assert response.status_code == 422, amount


# --- Motif de rejet --------------------------------------------------------------------------


def test_rejection_reason_keeps_line_breaks_and_tabs(env: Env) -> None:
    from tests.test_validation_a5 import IBAN_F, NEW_VENDOR

    doc = env.upload(NEW_VENDOR.but(number="T-1", iban=IBAN_F))
    reason = "Fournisseur inconnu.\r\nAppel du 12/12 :\tpas de commande."
    response = env.client.post(f"/api/documents/{doc['id']}/reject", json={"reason": reason})
    assert response.status_code == 200, response.text
    assert response.json()["rejection_reason"] == reason
