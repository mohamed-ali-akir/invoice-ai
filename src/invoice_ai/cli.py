"""Interface en ligne de commande : `invoice-ai <commande>`."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import date
from pathlib import Path


def cmd_synth(args: argparse.Namespace) -> int:
    from invoice_ai.synth import generate

    files = generate(
        args.n,
        Path(args.out),
        seed=args.seed,
        scan_ratio=args.scan_ratio,
        anomaly_ratio=args.anomaly_ratio,
        ref_date=date.fromisoformat(args.ref_date) if args.ref_date else None,
    )
    kinds = Counter(f.document.suffix for f in files)
    anomalies = Counter(a for f in files for a in f.invoice.anomalies)
    print(f"{len(files)} factures dans {args.out} : {dict(kinds)}")
    print(f"anomalies plantées : {dict(anomalies) or 'aucune'}")
    for f in files:
        flags = ",".join(f.invoice.anomalies) or "-"
        print(f"  {f.document.name:14} {f.invoice.language} {f.invoice.template:8} {flags}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    """Valide une facture synthétique en simulant une extraction parfaite (oracle)."""
    import json

    from invoice_ai.domain.decision import decide
    from invoice_ai.domain.normalize import normalize
    from invoice_ai.domain.rules import RuleContext, validate
    from invoice_ai.synth.model import SynthInvoice
    from invoice_ai.synth.raw import oracle_raw

    truth = json.loads(Path(args.truth).read_text(encoding="utf-8"))
    raw = oracle_raw(SynthInvoice.from_truth(truth))
    result = normalize(raw)
    issues = result.issues + validate(
        result.invoice, RuleContext(today=date.fromisoformat(truth["ref_date"]))
    )
    decision = decide(issues)
    print("brut (tel qu'imprimé) :", raw.model_dump_json(exclude_none=True))
    print("normalisé :", result.invoice.model_dump_json(exclude_none=True))
    print(f"anomalies plantées : {truth['anomalies'] or 'aucune'}")
    for issue in issues:
        print(f"  [{issue.severity}] {issue.code} ({issue.field}) : {issue.message}")
    print(f"décision : {decision.status}")
    return 0


def cmd_ocr(args: argparse.Namespace) -> int:
    from invoice_ai.ocr import load_document

    doc = load_document(Path(args.file))
    print(f"source : {doc.kind} ({len(doc.pages)} page(s))")
    print(f"mots : {len(doc.words)}")
    print(f"confiance moyenne : {doc.mean_confidence:.3f}")
    print()
    print(doc.text)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="invoice-ai", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    synth = sub.add_parser("synth", help="générer des factures synthétiques avec vérité terrain")
    synth.add_argument("--n", type=int, default=20)
    synth.add_argument("--out", default="data/synth")
    synth.add_argument("--seed", type=int, default=7)
    synth.add_argument("--scan-ratio", type=float, default=0.5)
    synth.add_argument("--anomaly-ratio", type=float, default=0.25)
    synth.add_argument("--ref-date", help="date de référence AAAA-MM-JJ (défaut : aujourd'hui)")
    synth.set_defaults(func=cmd_synth)

    check = sub.add_parser("validate", help="valider une facture synthétique (extraction oracle)")
    check.add_argument("truth", help="fichier .truth.json produit par `synth`")
    check.set_defaults(func=cmd_validate)

    ocr = sub.add_parser("ocr", help="lire un PDF ou une image : texte et confiance moyenne")
    ocr.add_argument("file")
    ocr.set_defaults(func=cmd_ocr)
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
