"""C4 : anti-fraude au-delà des sondes de l'audit.

IBAN copié sur celui d'un autre fournisseur, n° de TVA cherché dans le bloc fournisseur seulement,
limite de connexion par adresse IP en plus du compte, alerte au-delà d'un seuil global d'échecs.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from invoice_ai.api.auth import LoginThrottle
from invoice_ai.domain.models import Invoice, Party, RawInvoice, RawParty
from invoice_ai.domain.patterns import fill_missing_ids
from invoice_ai.domain.rules import RuleContext, validate
from tests.test_api import app_parts, invoice  # noqa: F401  (fixtures)
from tests.test_modele_francais import CTX, codes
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
