"""Débit mesuré (B5) : factures traitées par heure, par type de document, sur cette machine.

Usage : python scripts/debit.py [--json] [--n 20] [--nx 40] [--seed S]

Le script fait passer le pipeline de production (`process_document`, chargeur `load_document`,
extracteur LLM sur l'Ollama local) sur ces documents :
- PDF texte et scans : moitié du générateur synthétique (graine tirée au hasard), moitié des
  gabarits hors distribution de `scripts/probes/ood_templates.py` (en-têtes, colonnes, multi-page).
  Cette sonde a sa propre graine fixe : la graine du débit n'y choisit que le sous-ensemble ;
- Factur-X : PDF Factur-X tous différents (numéro, fournisseur, client, quantités, prix, taux),
  plus l'exemple officiel FNFE et les exemples officiels CII et UBL. Ils passent par le chemin
  de production des factures structurées (lecture du XML, contrôle de la page visible), sans LLM.
Une seule facture de chauffe, hors chrono, charge le modèle en mémoire ; tout le reste est chronométré
de bout en bout (lecture, OCR, extraction, règles).

Débit = documents menés jusqu'à une décision (approuvée ou en révision) par heure ; un document en
échec ne compte pas, et un seul échec met le type sous son plancher : son `per_hour` publié vaut
alors 0 (le débit brut reste dans `per_hour_brut`), car `grille.py` ne note que `per_hour`.
Les planchers sont relus dans `scripts/grille.py` (`DEBIT_FLOORS`), seule source.

Il écrit un rapport daté dans `reports/` et, en dernière ligne avec `--json`,
`{"per_hour": {"pdf_text": …, "scan": …, "facturx": …}, …}`. Code de sortie 1 si un type passe
sous son plancher (GRILLE.md, B5), 2 si Ollama est injoignable.
"""

from __future__ import annotations

import argparse
import ast
import json
import random
import re
import secrets
import statistics
import sys
import tempfile
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from invoice_ai.domain.rules import RuleContext
from invoice_ai.extraction.extractor import LlmExtractor
from invoice_ai.extraction.ollama import OllamaClient
from invoice_ai.ocr import load_document
from invoice_ai.pipeline import process_document
from invoice_ai.synth import generate

ROOT = Path(__file__).resolve().parents[1]

OFFICIELS = ROOT / "tests" / "fixtures" / "officiels"
OOD = ROOT / "scripts" / "probes" / "ood_templates.py"


def floors() -> dict[str, float]:
    """`DEBIT_FLOORS` de `scripts/grille.py`, lu sans importer le script."""
    text = (ROOT / "scripts" / "grille.py").read_text(encoding="utf-8")
    m = re.search(r"^DEBIT_FLOORS\s*=\s*(\{[^}]*\})", text, re.M)
    if m is None:
        raise SystemExit("DEBIT_FLOORS introuvable dans scripts/grille.py")
    return {str(k): float(v) for k, v in ast.literal_eval(m.group(1)).items()}


def ood_documents(out: Path, n: int, seed: int) -> tuple[list[Path], list[Path]]:
    """Gabarits hors distribution (PDF texte, scans). La sonde a sa propre graine fixe : on en
    génère plus qu'il n'en faut et la graine du débit choisit lesquels passent au chrono."""
    import subprocess

    count = 4 * n + 6
    subprocess.run([sys.executable, str(OOD), str(out), str(count)], check=True,
                   capture_output=True)  # fmt: skip
    docs = sorted(p for p in out.iterdir() if p.suffix in (".pdf", ".png"))
    rng = random.Random(seed)
    rng.shuffle(docs)
    pdfs = [p for p in docs if p.suffix == ".pdf"][:n]
    scans = [p for p in docs if p.suffix == ".png"][:n]
    if len(pdfs) < n or len(scans) < n:
        raise SystemExit(
            f"gabarits hors distribution insuffisants : {len(pdfs)} PDF, {len(scans)} scans"
        )
    return pdfs, scans


def facturx_documents(out: Path, n: int, seed: int) -> list[Path]:
    sys.path.insert(0, str(ROOT))
    from tests.einvoice_samples import DEFAULT, facturx_pdf

    rng = random.Random(seed)
    out.mkdir(parents=True, exist_ok=True)
    docs = [
        OFFICIELS / "Facture_FR_BASICWL.pdf",
        OFFICIELS / "CII_example3.xml",
        OFFICIELS / "ubl-tc434-example3.xml",
    ]
    vendors = [
        "Blanchet SAS",
        "Atelier Morel",
        "Durand et Fils",
        "Imprimerie Vasseur",
        "Lemaire SA",
    ]
    customers = ["Acme France", "Société Girard", "Cabinet Roux", "Boulangerie Petit"]
    for i in range(n - len(docs)):
        sample = DEFAULT.but(
            number=f"FX-{seed}-{i:04d}",
            issue=f"2026{rng.randint(1, 11):02d}{rng.randint(1, 28):02d}",
            vendor=rng.choice(vendors),
            customer=rng.choice(customers),
            quantity=Decimal(rng.randint(1, 40)),
            unit_price=Decimal(rng.randint(500, 250000)) / 100,
            rate=Decimal(rng.choice(["20.00", "10.00", "5.50"])),
        )
        docs.append(facturx_pdf(out / f"fx-{i:04d}.pdf", sample))
    return docs


def timed_run(
    files: list[Path], extractor: LlmExtractor, today: date
) -> tuple[float, int, list[float]]:
    """Traite `files` l'un après l'autre ; rend (secondes, documents en échec, durées)."""
    failed = 0
    durations = []
    start = time.perf_counter()
    for path in files:
        t0 = time.perf_counter()
        result = process_document(
            path, loader=load_document, extractor=extractor, context=RuleContext(today=today)
        )
        durations.append(time.perf_counter() - t0)
        failed += result.status == "failed"
    return time.perf_counter() - start, failed, durations


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="dernière ligne en JSON")
    parser.add_argument("--n", type=int, default=20, help="factures par type passant par le LLM")
    parser.add_argument("--nx", type=int, default=40, help="factures Factur-X")
    parser.add_argument("--seed", type=int, default=None, help="graine (défaut : tirée au hasard)")
    args = parser.parse_args()
    if args.n < 2 or args.nx < 4:
        parser.error("--n doit valoir au moins 2 et --nx au moins 4")
    floor = floors()

    client = OllamaClient()
    if not client.is_available():
        print(f"Ollama ou le modèle {client.model} indisponible", file=sys.stderr)
        if args.json:
            print(json.dumps({"erreur": "Ollama indisponible", "model": client.model}))
        return 2
    extractor = LlmExtractor(client=client)
    seed = args.seed if args.seed is not None else secrets.randbelow(10**6)
    today = datetime.now().astimezone().date()

    with tempfile.TemporaryDirectory(prefix="debit-") as tmp:
        work = Path(tmp)
        half = args.n // 2
        ood_pdfs, ood_scans = ood_documents(work / "ood", args.n - half, seed)
        warm = generate(1, work / "chauffe", seed=seed + 2, scan_ratio=0.0)[0].document
        pdfs = [g.document for g in generate(half, work / "pdf", seed=seed, scan_ratio=0.0)]
        pdfs += ood_pdfs
        scans = [g.document for g in generate(half, work / "scan", seed=seed + 1, scan_ratio=1.0)]
        scans += ood_scans
        facturx = facturx_documents(work / "fx", args.nx, seed)

        timed_run([warm], extractor, today)  # chauffe : charge le modèle, hors chrono
        runs = {
            "pdf_text": timed_run(pdfs, extractor, today),
            "scan": timed_run(scans, extractor, today),
            "facturx": timed_run(facturx, extractor, today),
        }

    counts = {k: len(d) for k, (_, _, d) in runs.items()}
    if counts != {"pdf_text": args.n, "scan": args.n, "facturx": args.nx}:
        raise SystemExit(f"documents chronométrés inattendus : {counts}")
    failed = {k: f for k, (_, f, _) in runs.items()}
    per_hour = {
        k: round((counts[k] - failed[k]) * 3600 / max(secs, 1e-9), 1)
        for k, (secs, _, _) in runs.items()
    }
    median = {k: round(statistics.median(d), 2) for k, (_, _, d) in runs.items()}
    spread = {k: round(statistics.pstdev(d), 2) for k, (_, _, d) in runs.items()}
    below = [k for k in floor if per_hour[k] < floor[k] or failed[k] > 0]

    stamp = datetime.now().astimezone().strftime("%Y-%m-%d-%H%M")
    report = ROOT / "reports" / f"debit-{stamp}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    rows = "\n".join(
        f"| {k} | {counts[k]} | {runs[k][0]:.1f} | {median[k]} | {spread[k]} | {per_hour[k]} "
        f"| {floor[k]:.0f} | {failed[k]} |"
        for k in floor
    )
    report.write_text(
        f"# Débit {stamp} — modèle {client.model}, graine {seed}\n\n"
        "| type | documents | secondes | médiane s/doc | écart-type s | par heure | plancher "
        "| en échec |\n"
        f"|---|---|---|---|---|---|---|---|\n{rows}\n\n"
        f"Sous le plancher : {', '.join(below) or 'aucun'}\n",
        encoding="utf-8",
        newline="\n",
    )
    print(report.read_text(encoding="utf-8"))
    if args.json:
        print(
            json.dumps(
                {
                    "per_hour": {k: 0.0 if failed[k] else v for k, v in per_hour.items()},
                    "per_hour_brut": per_hour,
                    "documents": counts,
                    "en_echec": failed,
                    "mediane_s": median,
                    "ecart_type_s": spread,
                    "sous_plancher": below,
                    "model": client.model,
                    "graine": seed,
                }
            )
        )
    return 1 if below else 0


if __name__ == "__main__":
    sys.exit(main())
