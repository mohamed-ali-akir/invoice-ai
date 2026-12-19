"""Mesure de l'OCR sur des factures synthétiques : les champs de la vérité sont-ils dans le texte ?

Usage : `python scripts/measure_ocr.py data/synth-ocr [--compare]`.
Pour chaque document : numéro de facture, total (chiffres seuls, ligne par ligne), n° TVA et IBAN
(sans espaces). Affiche le taux par champ, séparé PDF / scans, et la confiance moyenne.
`--compare` mesure plusieurs prétraitements sur les scans seulement.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from invoice_ai.domain.document import OcrDocument
from invoice_ai.ocr import PreprocessOptions, load_document

FIELDS = ("invoice_number", "total", "vat_id", "iban")
VARIANTS: dict[str, PreprocessOptions] = {
    "brut": PreprocessOptions(deskew=False, denoise=False, relight=False),
    "redressement": PreprocessOptions(denoise=False, relight=False),
    "débruitage": PreprocessOptions(deskew=False, relight=False),
    "redr.+débr.": PreprocessOptions(relight=False),
    "redr.+débr.+fond": PreprocessOptions(),
}


def compact(text: str) -> str:
    return re.sub(r"\s+", "", text).upper()


def digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def found_fields(doc: OcrDocument, truth: dict[str, Any]) -> dict[str, bool | None]:
    """True/False par champ ; None si la vérité n'a pas ce champ."""
    text = compact(doc.text)
    line_digits = [digits(line) for line in doc.text.splitlines()]
    vendor = truth["vendor"]
    expected = {
        "invoice_number": truth["invoice_number"],
        "vat_id": vendor["vat_id"],
        "iban": vendor["iban"],
    }
    result: dict[str, bool | None] = {
        name: (compact(value) in text) if value else None for name, value in expected.items()
    }
    total = digits(truth["total"])
    result["total"] = any(total in line for line in line_digits)
    return result


def measure(
    folder: Path, options: PreprocessOptions, only_scans: bool
) -> dict[str, dict[str, Any]]:
    truths = [
        json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.truth.json"))
    ]
    if only_scans:
        truths = [t for t in truths if t["scan"]]

    def run(truth: dict[str, Any]) -> tuple[str, OcrDocument, dict[str, bool | None]]:
        doc = load_document(folder / truth["file"], options)
        return ("scan" if truth["scan"] else "pdf"), doc, found_fields(doc, truth)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, truths))

    groups: dict[str, dict[str, Any]] = {}
    for group, doc, found in results:
        stats = groups.setdefault(
            group, {"n": 0, "conf": 0.0, "misses": [], **{f: [0, 0] for f in FIELDS}}
        )
        stats["n"] += 1
        stats["conf"] += doc.mean_confidence
        for field, ok in found.items():
            if ok is None:
                continue
            stats[field][1] += 1
            stats[field][0] += int(ok)
            if not ok:
                stats["misses"].append(f"{Path(doc.source).name}:{field}")
    return groups


def report(name: str, groups: dict[str, dict[str, Any]], seconds: float) -> None:
    for group in ("pdf", "scan"):
        stats = groups.get(group)
        if not stats:
            continue
        parts = []
        for field in FIELDS:
            ok, total = stats[field]
            parts.append(
                f"{field} {ok}/{total} ({100 * ok / total:.0f} %)" if total else f"{field} -"
            )
        conf = stats["conf"] / stats["n"]
        print(f"{name:15} {group:4} n={stats['n']:2}  conf={conf:.3f}  " + "  ".join(parts))
        if stats["misses"]:
            print(f"{'':15} manqués : {', '.join(stats['misses'])}")
    print(f"{'':15} durée {seconds:.1f} s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--compare", action="store_true", help="comparer les prétraitements")
    args = parser.parse_args()
    variants = VARIANTS if args.compare else {"défaut": PreprocessOptions()}
    for name, options in variants.items():
        start = time.perf_counter()
        groups = measure(args.folder, options, only_scans=args.compare)
        report(name, groups, time.perf_counter() - start)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
