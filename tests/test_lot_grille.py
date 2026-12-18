"""Lot de mesure de B2 et B3 (`scripts/lot_grille.py`) et sortie brute de `invoice-ai eval --json`."""

import importlib.util
import json
import random
import sys
from dataclasses import asdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from invoice_ai import cli
from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.models import Invoice, RawInvoice
from invoice_ai.domain.rules import RULE_CODES, RuleContext
from invoice_ai.evaluation import CHECKED_FIELDS, other_vendor_ibans
from invoice_ai.ocr import load_document
from invoice_ai.pipeline import process_document
from invoice_ai.storage.db import match_key
from invoice_ai.synth.degrade import degrade, rasterize_first_page

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("lot_grille", ROOT / "scripts" / "lot_grille.py")
assert _spec and _spec.loader
lot = importlib.util.module_from_spec(_spec)
sys.modules["lot_grille"] = lot
_spec.loader.exec_module(lot)

QUOTAS = {"scan": 0.40, "ood": 0.25, "multi_taux": 0.20, "avoir_acompte": 0.10}
"""Seuils de `scripts/grille.py` (QUOTAS) pour un lot de 150."""


def planned_truths(seed: int, n: int) -> list[dict[str, Any]]:
    truths = []
    for doc, scan in lot.planned(seed, n):
        truth = lot.truth_of(doc, seed, lot.ref_for(seed))
        truth["scan"] = {"planned": True} if scan else None
        truths.append(truth)
    return truths


@pytest.mark.parametrize("seed", [11, 523017])
def test_a_lot_of_150_meets_every_quota_and_plants_every_b3_type(seed: int) -> None:
    truths = planned_truths(seed, 150)
    comp = lot.composition(truths, seed)
    for key, share in QUOTAS.items():
        assert comp[key] >= share * 150, (key, comp)
    assert comp["documents_anomalie"] >= 30
    assert all(comp["types"][t] >= 1 for t in lot.B3_TYPES), comp["types"]
    for t in truths:
        assert t["ref_date"] == lot.ref_for(seed).isoformat()
        assert t["document_type"] in ("facture", "avoir", "acompte")
        assert t["expected_issues"] == sorted(
            {c for a in t["anomalies"] for c in lot.EXPECTED_ISSUES[a]}
        )
        rates = {x["rate"] for x in t["tax_breakdown"]}
        assert len(rates) == len(t["tax_breakdown"])


def test_credit_notes_and_deposits_read_like_the_real_thing() -> None:
    truths = planned_truths(11, 150)
    credit = [t for t in truths if t["document_type"] == "avoir"]
    deposit = [t for t in truths if t["document_type"] == "acompte"]
    assert credit and deposit
    for t in credit:
        assert t["refers_to"] and t["refers_date"] <= t["invoice_date"] <= t["ref_date"]
        assert t["invoice_number"].startswith("AV-")
        # Montants de vérité = montants imprimés, signe compris (le pipeline ne les retourne pas).
        assert Decimal(t["total"]) == sum(Decimal(x["amount"]) for x in t["tax_breakdown"]) + sum(
            Decimal(x["amount"]) for x in t["lines"]
        )
    assert {Decimal(t["total"]) < 0 for t in credit} == {True, False}
    for t in deposit:
        assert t["lines"][0]["description"].startswith("Acompte de ")


def test_expected_codes_are_rule_codes() -> None:
    assert set(lot.EXPECTED_ISSUES) == set(lot.B3_TYPES)
    assert all(set(codes) <= RULE_CODES for codes in lot.EXPECTED_ISSUES.values())


def test_borrowed_ibans_come_from_a_vendor_already_paid_earlier_in_the_lot() -> None:
    truths = planned_truths(11, 150)
    for i, t in enumerate(truths):
        kind = set(t["anomalies"]) & {"unknown_vendor_known_iban", "iban_near_known"}
        if not kind:
            continue
        earlier = [u for u in truths[:i] if not u["anomalies"]]
        paid = {u["vendor"]["iban"]: u["vendor"]["name"] for u in earlier}
        assert t["vendor"]["name"] not in {u["vendor"]["name"] for u in truths[:i]}
        if "unknown_vendor_known_iban" in kind:
            assert t["vendor"]["iban"] in paid
        else:
            iban = t["vendor"]["iban"]
            assert iban not in paid
            near = [p for p in paid if sum(a != b for a, b in zip(p, iban, strict=True)) == 2]
            assert near, iban


def test_two_seeds_draw_different_unknown_layouts() -> None:
    def shapes(seed: int) -> set[str]:
        return {
            json.dumps({k: v for k, v in asdict(x).items() if k != "name"}, sort_keys=True)
            for x in lot.ood_layouts(seed)
        }

    assert shapes(1) != shapes(2)
    assert not shapes(1) & shapes(2)
    used = {t["template"] for t in planned_truths(7, 150) if t["ood_seed"] == 7}
    assert len(used) >= 4 and all(name.startswith("ood-7-") for name in used)


def test_reference_date_is_drawn_from_the_seed() -> None:
    dates = {lot.ref_for(s) for s in range(40)}
    assert len(dates) > 30 and lot.ref_for(3) == lot.ref_for(3)
    assert max(dates) - min(dates) <= timedelta(days=730)


def test_anomalies_are_spread_over_the_whole_lot_and_reach_credit_notes_and_deposits() -> None:
    kinds: set[str] = set()
    for seed in (11, 523017, 7):
        truths = planned_truths(seed, 150)
        planted = [i for i, t in enumerate(truths) if t["anomalies"]]
        assert min(planted) < 15 and max(planted) > 135, planted
        kinds |= {truths[i]["document_type"] for i in planted}
        for t in truths:
            for a in t["anomalies"]:
                assert a in lot.ALLOWED_BY_KIND[t["document_type"]], (a, t["document_type"])
    assert kinds == {"facture", "avoir", "acompte"}


def _gap_to_clean(png: Path, pdf: Path) -> float:
    """Écart moyen de gris entre le scan et le rendu propre, ramenés à la même petite taille."""
    size = (200, 283)
    scan = np.asarray(Image.open(png).convert("L").resize(size), dtype=float)
    clean = np.asarray(rasterize_first_page(pdf, 100).resize(size), dtype=float)
    return float(np.abs(scan - clean).mean())


SCAN_GAP_MIN = 25.0
"""Écart minimal au rendu propre : 31 à 54 pour la dégradation du lot (sévérité 0,5 à 1), 9 à 31
pour celle du générateur `synth` (sévérité 0,2 à 1) ; mesuré le 18/12/2026."""


def test_scans_of_the_lot_are_really_degraded(tmp_path: Path) -> None:
    doc = next(d for d in lot.build_lot(3, 12, lot.ref_for(3)) if d.kind == "facture")
    pdf = tmp_path / "propre.pdf"
    lot.render(doc, pdf)
    with pytest.raises(ValueError):
        lot.scan_degrade(pdf, tmp_path / "x.png", random.Random(1), 0.3)
    for k in range(3):
        png = tmp_path / f"scan{k}.png"
        params = lot.scan_degrade(pdf, png, random.Random(k), lot.MIN_SEVERITY)
        assert 100 <= params["dpi"] <= 200 and len(params["jpeg_quality"]) == 2
        assert _gap_to_clean(png, pdf) >= SCAN_GAP_MIN, params
    # Le banc mord : la dégradation connue du pipeline, même à mi-sévérité, reste sous le seuil.
    old = tmp_path / "ancien.png"
    degrade(pdf, old, random.Random(1), severity=0.5)
    assert _gap_to_clean(old, pdf) < SCAN_GAP_MIN


def test_same_seed_writes_the_same_files(tmp_path: Path) -> None:
    lot.write_lot(5, 10, tmp_path / "a")
    lot.write_lot(5, 10, tmp_path / "b")
    files = sorted(p.name for p in (tmp_path / "a").iterdir())
    assert files == sorted(p.name for p in (tmp_path / "b").iterdir())
    assert any(f.endswith(".png") for f in files) and any(f.endswith(".pdf") for f in files)
    for truth_file in (tmp_path / "a").glob("*.truth.json"):
        scan = json.loads(truth_file.read_text(encoding="utf-8"))["scan"]
        if scan is not None:
            assert scan["generator"] == "lot_grille" and scan["severity"] >= lot.MIN_SEVERITY
    for name in files:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes(), name
    other = tmp_path / "c"
    lot.write_lot(6, 10, other)
    assert (other / "doc-0001.truth.json").read_bytes() != (
        tmp_path / "a" / "doc-0001.truth.json"
    ).read_bytes()


class LotOracle:
    """Lecteur parfait : recopie ce que le lot a imprimé (vérité à côté du document)."""

    def extract(self, document: OcrDocument) -> RawInvoice:
        truth_path = Path(document.source).with_suffix(".truth.json")
        return lot.oracle_raw(json.loads(truth_path.read_text(encoding="utf-8")))


class FakeClient:
    model = "oracle"

    def __init__(self, model: str | None = None) -> None:
        pass

    def is_available(self) -> bool:
        return True


@pytest.fixture(scope="module")
def oracle_eval(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    """Lot de 24 sans scan (couche texte), passé par `invoice-ai eval --json` avec l'oracle."""
    folder = tmp_path_factory.mktemp("lot")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lot, "plan_scans", lambda seed, n: set())
        lot.write_lot(41, 24, folder)
        mp.setattr("invoice_ai.extraction.ollama.OllamaClient", FakeClient)
        mp.setattr("invoice_ai.extraction.extractor.LlmExtractor", lambda client: LotOracle())
        out = folder.parent / "eval.json"
        code = cli.main(
            ["eval", str(folder), "--json", str(out), "--seed", "41",
             "--out", str(folder.parent / "eval.md")]
        )  # fmt: skip
    assert code == 0
    return folder, json.loads(out.read_text(encoding="utf-8"))


def test_eval_json_lists_every_document_with_its_checked_fields(
    oracle_eval: tuple[Path, dict[str, Any]],
) -> None:
    folder, raw = oracle_eval
    assert raw["seed"] == 41
    names = [c["name"] for c in raw["cases"]]
    truths = {p.name.removesuffix(".truth.json") for p in folder.glob("*.truth.json")}
    assert len(names) == len(set(names)) == 24 and set(names) == truths
    for case in raw["cases"]:
        assert set(case) == {"name", "status", "checked", "issues"}
        assert case["status"] in ("approved", "needs_review", "failed")
        assert set(case["checked"]) == set(CHECKED_FIELDS)
        assert all(case["checked"].values())  # lecture parfaite
        assert all(isinstance(code, str) for code in case["issues"])


def test_each_planted_anomaly_is_flagged_with_its_expected_code(
    oracle_eval: tuple[Path, dict[str, Any]],
) -> None:
    folder, raw = oracle_eval
    seen: set[str] = set()
    for case in raw["cases"]:
        truth = json.loads((folder / f"{case['name']}.truth.json").read_text(encoding="utf-8"))
        if truth["anomalies"]:
            seen |= set(truth["anomalies"])
            assert case["status"] == "needs_review", case
            assert set(truth["expected_issues"]) <= set(case["issues"]), (truth["anomalies"], case)
        elif truth["document_type"] == "facture" and "new_vendor_iban" not in case["issues"]:
            assert case["status"] == "approved", case
    assert seen == set(lot.B3_TYPES)


def test_expected_codes_hold_for_every_kind_of_document_that_carries_the_anomaly(
    tmp_path: Path,
) -> None:
    """Pour chaque couple (type de document, anomalie) du lot : un document rendu, lu par
    l'oracle, passé par le pipeline avec le contexte du banc (IBAN déjà payés), lève les codes
    attendus."""
    seed = 523017
    docs = lot.build_lot(seed, 150, lot.ref_for(seed))
    truths = [lot.truth_of(d, seed, lot.ref_for(seed)) for d in docs]
    done: set[tuple[str, str]] = set()
    for i, (doc, truth) in enumerate(zip(docs, truths, strict=True)):
        if not truth["anomalies"] or (doc.kind, truth["anomalies"][0]) in done:
            continue
        done.add((doc.kind, truth["anomalies"][0]))
        earlier = [t for t in truths[:i] if not t["anomalies"]]
        paid_by = [
            (match_key(t["vendor"]["name"]), match_key(t["vendor"]["vat_id"]), t["vendor"]["iban"])
            for t in earlier
        ]
        known = {match_key(t["vendor"]["name"]): t["vendor"]["iban"] for t in earlier}

        def known_ibans(inv: Invoice, k: dict[str | None, str] = known) -> frozenset[str] | None:
            iban = k.get(match_key(inv.vendor.name))
            return frozenset({iban}) if iban else None

        context = RuleContext(
            today=date.fromisoformat(truth["ref_date"]),
            known_ibans=known_ibans,
            other_vendor_ibans=lambda inv, p=paid_by: other_vendor_ibans(p, inv),
        )
        pdf = tmp_path / f"{doc.id}.pdf"
        lot.render(doc, pdf)
        (tmp_path / f"{doc.id}.truth.json").write_text(json.dumps(truth), encoding="utf-8")
        result = process_document(pdf, loader=load_document, extractor=LotOracle(), context=context)
        codes = {i.code for i in result.issues if i.severity in ("error", "warning")}
        assert result.status == "needs_review"
        assert set(truth["expected_issues"]) <= codes, (doc.kind, truth["anomalies"], codes)
    kinds_with_anomaly = {k for k, _ in done}
    assert kinds_with_anomaly == {"facture", "avoir", "acompte"}, done
    assert {a for _, a in done} == set(lot.B3_TYPES)


def test_without_the_iban_of_other_vendors_the_borrowed_iban_would_pass(
    oracle_eval: tuple[Path, dict[str, Any]],
) -> None:
    """Les deux anomalies d'IBAN ne sont attrapées que par `iban_not_borrowed`, alimenté comme
    en production par les IBAN payés aux autres fournisseurs."""
    folder, raw = oracle_eval
    for case in raw["cases"]:
        truth = json.loads((folder / f"{case['name']}.truth.json").read_text(encoding="utf-8"))
        if set(truth["anomalies"]) & {"unknown_vendor_known_iban", "iban_near_known"}:
            blocking = set(case["issues"]) - {"new_vendor_iban"}
            assert blocking == set(truth["expected_issues"]), case
