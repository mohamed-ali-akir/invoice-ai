"""Générateur de factures synthétiques à vérité terrain connue (outil de test et d'évaluation)."""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from invoice_ai.synth.degrade import degrade
from invoice_ai.synth.francais import french_invoice
from invoice_ai.synth.model import ANOMALIES, SynthInvoice, build_invoice, make_vendor_pool
from invoice_ai.synth.raw import EXPECTED_ISSUE
from invoice_ai.synth.render import render_pdf


@dataclass(frozen=True)
class GeneratedFile:
    document: Path
    truth: Path
    invoice: SynthInvoice


def generate(
    count: int,
    out_dir: Path,
    *,
    seed: int = 7,
    scan_ratio: float = 0.5,
    anomaly_ratio: float = 0.25,
    ref_date: date | None = None,
    french: bool = False,
) -> list[GeneratedFile]:
    """Génère `count` factures dans `out_dir` : un document (PDF ou PNG) + un `.truth.json`.

    La sélection des anomalies tourne sur la liste complète pour que chaque type soit représenté.
    `french` : chaque facture française propre reçoit les mentions obligatoires et, à tour de
    rôle, un cas de `francais.CASES` (plusieurs taux, avoir, acompte, solde, remise).
    """
    rng = random.Random(seed)
    french_rng = random.Random(f"francais-{seed}")
    french_count = 0
    ref = ref_date or datetime.now().astimezone().date()
    out_dir.mkdir(parents=True, exist_ok=True)
    pool = make_vendor_pool(rng)

    n_anomalies = round(count * anomaly_ratio)
    anomaly_slots = set(rng.sample(range(count), n_anomalies)) if n_anomalies else set()
    anomaly_cycle = list(ANOMALIES)
    rng.shuffle(anomaly_cycle)

    issued: list[SynthInvoice] = []
    results: list[GeneratedFile] = []
    next_anomaly = 0
    for index in range(1, count + 1):
        candidates: list[str] = []
        if index - 1 in anomaly_slots:
            start = next_anomaly % len(anomaly_cycle)
            candidates = anomaly_cycle[start:] + anomaly_cycle[:start]
            next_anomaly += 1
        inv = build_invoice(index, rng, pool, issued, ref, candidates)
        issued.append(inv)
        if french and inv.country == "FR" and not inv.anomalies:
            inv = french_invoice(inv, french_count, french_rng, issued)
            french_count += 1

        pdf_path = out_dir / f"{inv.id}.pdf"
        render_pdf(inv, pdf_path)
        truth = inv.truth()
        truth["expected_issues"] = [EXPECTED_ISSUE[a] for a in inv.anomalies]
        truth["ref_date"] = ref.isoformat()
        if rng.random() < scan_ratio:
            scan_path = out_dir / f"{inv.id}.png"
            truth["scan"] = degrade(pdf_path, scan_path, rng, severity=rng.uniform(0.2, 1.0))
            pdf_path.unlink()
            document = scan_path
        else:
            truth["scan"] = None
            document = pdf_path
        truth["file"] = document.name
        truth_path = out_dir / f"{inv.id}.truth.json"
        truth_path.write_text(
            json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
        )
        results.append(GeneratedFile(document=document, truth=truth_path, invoice=inv))
    return results
