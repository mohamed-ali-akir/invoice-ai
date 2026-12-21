"""Cas français du générateur (GRILLE A2) : `invoice-ai synth --french` écrit un lot dont la vérité,
la page imprimée et la lecture se contrôlent l'une par l'autre."""

import json
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
import pytest
from stdnum.fr import siren, siret

from invoice_ai import cli
from invoice_ai.domain.rules import RuleContext
from invoice_ai.pipeline import process_document
from invoice_ai.synth import generate
from invoice_ai.synth.francais import CASES
from invoice_ai.synth.model import FRENCH_FIELDS, SynthInvoice
from tests.helpers import OracleExtractor, text_layer

REF = date(2026, 6, 15)
Truth = dict[str, Any]


def read(path: Path) -> Truth:
    truth: Truth = json.loads(path.read_text(encoding="utf-8"))
    return truth


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("francais")
    options = {"--n": 60, "--out": out, "--seed": 3, "--scan-ratio": 0, "--anomaly-ratio": 0.2}
    argv = [str(x) for pair in options.items() for x in pair]
    assert cli.main(["synth", *argv, "--ref-date", REF.isoformat(), "--french"]) == 0
    return out


@pytest.fixture(scope="module")
def french(folder: Path) -> list[Truth]:
    truths = [read(p) for p in sorted(folder.glob("*.truth.json"))]
    return [t for t in truths if "document_type" in t]


def case_of(truth: Truth) -> str:
    if truth["document_type"] != "facture":
        return str(truth["document_type"])
    keys = {"tax_breakdown": "multi_taux", "prepaid": "solde", "discount": "remise"}
    [case] = [name for key, name in keys.items() if key in truth]
    return case


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), ROUND_HALF_UP)


def page_text(document: Path) -> str:
    pdf = pdfium.PdfDocument(document)
    text = " ".join(pdf[0].get_textpage().get_text_range().split())
    pdf.close()
    return text


@pytest.mark.grille("A2", "synth_nouveaux_cas")
def test_command_writes_every_french_case_in_both_layouts(
    folder: Path, french: list[Truth]
) -> None:
    assert {(case_of(t), t["template"]) for t in french} == {
        (case, template) for case in CASES for template in ("classic", "compact")
    }
    everything = [read(p) for p in folder.glob("*.truth.json")]
    assert len(french) == sum(t["country"] == "FR" and not t["anomalies"] for t in everything)


@pytest.mark.grille("A2", "synth_nouveaux_cas")
def test_truth_follows_french_invoicing_rules(french: list[Truth]) -> None:
    for t in french:
        amount = {k: Decimal(t[k]) for k in ("subtotal", "tax_amount", "total")}
        lines = sum(Decimal(line["amount"]) for line in t["lines"])
        assert lines - Decimal(t.get("discount", 0)) == amount["subtotal"], t
        assert amount["subtotal"] + amount["tax_amount"] == amount["total"], t
        rates = t.get("tax_breakdown") or [
            {"rate": t["tax_rate"], "base": t["subtotal"], "amount": t["tax_amount"]}
        ]
        for vat in rates:
            assert cents(Decimal(vat["base"]) * Decimal(vat["rate"]) / 100) == Decimal(
                vat["amount"]
            ), t
        assert sum(Decimal(vat["base"]) for vat in rates) == amount["subtotal"], t
        assert sum(Decimal(vat["amount"]) for vat in rates) == amount["tax_amount"], t

        vendor = t["vendor"]
        assert siren.is_valid(vendor["siren"]) and siret.is_valid(vendor["siret"]), t
        assert vendor["siret"].startswith(vendor["siren"]), t
        assert vendor["vat_id"].endswith(vendor["siren"]), t
        assert vendor["siren"] in vendor["rcs"].replace(" ", ""), t
        assert siren.is_valid(t["customer"]["siren"]), t
        assert t["late_penalty"] and t["early_payment_discount"], t
        assert t["recovery_fee"] == "40.00", t
        goods, services = (
            "biens" in t["operation_category"],
            "services" in t["operation_category"],
        )
        assert goods or services, t
        assert ("delivery_address" in t) == goods, t
        assert services or "vat_on_debits" not in t, t
    assert any("vat_on_debits" in t for t in french)
    assert len({t["operation_category"] for t in french}) == 3


@pytest.mark.grille("A2", "synth_nouveaux_cas")
def test_several_rates_and_discounts_are_real(french: list[Truth]) -> None:
    """Relecture neuve : un seul « taux multiple » ou une remise de 0 % restaient cohérents."""
    for t in french:
        if case_of(t) == "multi_taux":
            bases: dict[str, Decimal] = defaultdict(Decimal)
            for line in t["lines"]:
                bases[line["rate"]] += Decimal(line["amount"])
            assert len(bases) >= 2, t
            assert dict(bases) == {v["rate"]: Decimal(v["base"]) for v in t["tax_breakdown"]}, t
            assert t["tax_rate"] == t["lines"][0]["rate"], t
        if case_of(t) == "remise":
            assert Decimal(t["discount"]) > 0, t


@pytest.mark.grille("A2", "synth_nouveaux_cas")
def test_rates_discounts_and_origins_are_printed(folder: Path, french: list[Truth]) -> None:
    for t in french:
        text = page_text(folder / t["file"])
        for vat in t.get("tax_breakdown", []):
            assert f"TVA {vat['rate'].replace('.', ',')} % sur" in text, t
        for line in t["lines"]:
            if "rate" in line:  # une désignation peut revenir sur deux lignes de taux différents
                rows = [cells[:60] for cells in text.split(line["description"])[1:]]
                assert any(f" {line['rate'].replace('.', ',')} % " in cells for cells in rows), t
        if "discount" in t:
            assert t["discount_reason"] and t["discount_reason"] in text, t
        assert t.get("refers_to", "") in text, t
        if "refers_date" in t:
            origin = date.fromisoformat(t["refers_date"])
            assert f"{origin:%d/%m/%Y}" in text or origin.isoformat() in text, t


@pytest.mark.grille("A2", "synth_nouveaux_cas")
def test_credit_notes_deposits_and_balances_are_linked(folder: Path, french: list[Truth]) -> None:
    everything = [read(p) for p in folder.glob("*.truth.json")]
    numbers = {(t["vendor"]["name"], t["invoice_number"]) for t in everything}
    for t in french:
        case = case_of(t)
        if case in ("avoir", "solde"):
            prefix = t["invoice_number"][:-5]
            assert t["refers_to"].startswith(prefix) and t["refers_to"] < t["invoice_number"], t
            # Sinon, l'origine aurait une autre date ou un autre type que la facture du lot.
            assert (t["vendor"]["name"], t["refers_to"]) not in numbers, t
        else:
            assert "refers_to" not in t, t
        if case == "avoir":
            assert t["refers_date"] < t["invoice_date"] and t["due_date"] is None, t
        if case == "acompte":
            assert t["amount_due"] == t["total"] and "prepaid" not in t, t
        if case == "solde":
            assert 0 < Decimal(t["prepaid"]) < Decimal(t["total"]), t
            assert Decimal(t["total"]) - Decimal(t["prepaid"]) == Decimal(t["amount_due"]), t
    credits = [Decimal(t["total"]) for t in french if case_of(t) == "avoir"]
    assert min(credits) < 0 < max(credits)  # les deux façons d'imprimer un avoir


@pytest.mark.grille("A2", "synth_nouveaux_cas")
def test_perfect_reading_of_the_page_is_approved(folder: Path, french: list[Truth]) -> None:
    """Chaque valeur lue figure sur la page, et aucune mention imprimée ne déclenche un filet : une
    lecture parfaite est approuvée, sauf l'avoir, toujours relu par un humain."""
    one_each = {(case_of(t), t["template"], t["total"][0] == "-"): t for t in french}
    for (case, _, _), t in one_each.items():
        document = folder / t["file"]
        result = process_document(
            document,
            loader=text_layer,
            extractor=OracleExtractor(),
            context=RuleContext(today=REF),
        )
        reasons = {i.code for i in result.issues if i.severity != "info"}
        assert reasons == ({"credit_note"} if case == "avoir" else set()), (t, result.issues)

        text = page_text(document)
        mentions = [t["vendor"]["rcs"], t["late_penalty"], t["early_payment_discount"]]
        mentions += [t["operation_category"], t.get("delivery_address"), t.get("vat_on_debits")]
        for mention in filter(None, mentions):
            assert mention in text, (mention, t)


def test_truth_can_be_read_back(french: list[Truth]) -> None:
    for t in french:
        again = SynthInvoice.from_truth(t).truth()
        assert again == {k: t[k] for k in again}
        assert FRENCH_FIELDS & set(t) == FRENCH_FIELDS & set(again)


def test_the_option_only_touches_clean_french_invoices(tmp_path: Path) -> None:
    """Les tirages des cas français n'avancent pas ceux du reste du lot."""
    plain = generate(30, tmp_path / "a", seed=8, scan_ratio=0.0, ref_date=REF)
    changed = generate(30, tmp_path / "b", seed=8, scan_ratio=0.0, ref_date=REF, french=True)
    kept = ("id", "template", "invoice_number", "invoice_date", "currency", "anomalies")
    touched = 0
    for before, after in zip(plain, changed, strict=True):
        old, new = read(before.truth), read(after.truth)
        assert not FRENCH_FIELDS & (set(old) | set(old["vendor"]) | set(old["customer"]))
        if old["country"] == "FR" and not old["anomalies"]:
            touched += 1
            assert {k: old[k] for k in kept} == {k: new[k] for k in kept}
            assert old["vendor"].items() <= new["vendor"].items()
            assert old["customer"].items() <= new["customer"].items()
        else:
            assert old == new
    assert 0 < touched < 30
