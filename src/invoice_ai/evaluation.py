"""Banc d'évaluation : fait passer le pipeline sur des factures synthétiques et compare à la vérité.

Métriques (voir SPEC.md, « Définition de terminé ») :
- erreurs silencieuses : factures approuvées avec un champ principal ou l'IBAN faux, ou porteuses
  d'une anomalie plantée. Objectif : 0, publié avec sa borne haute à 95 % (petit échantillon).
- rappel des anomalies : part des anomalies plantées envoyées en révision *pour la bonne raison*
  (le code attendu figure parmi les motifs ; une révision pour un autre motif ne compte pas).
- exactitude par champ : valeur normalisée = vérité.
- taux de révision des factures propres, avec les raisons, pour régler les seuils.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from invoice_ai.domain.models import CORE_FIELDS, Invoice
from invoice_ai.domain.rules import RuleContext
from invoice_ai.extraction.extractor import Extractor
from invoice_ai.pipeline import Loader, Result, process_document
from invoice_ai.storage.db import match_key

CHECKED_FIELDS = (
    *CORE_FIELDS,
    "due_date",
    "subtotal",
    "tax_amount",
    "vendor.vat_id",
    "vendor.iban",
    "purchase_order",
    "customer.name",
)

SILENT_FIELDS = (*CORE_FIELDS, "vendor.iban")
"""Un IBAN faux approuvé envoie le paiement ailleurs : c'est une erreur silencieuse."""


def upper_bound(errors: int, n: int, confidence: float = 0.95) -> float | None:
    """Borne haute unilatérale (Clopper-Pearson) du vrai taux d'erreur après `errors` sur `n`."""
    if n == 0:
        return None

    def cdf(p: float) -> float:
        return sum(math.comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(errors + 1))

    low, high = errors / n, 1.0
    for _ in range(60):
        mid = (low + high) / 2
        if cdf(mid) > 1 - confidence:
            low = mid
        else:
            high = mid
    return high


def expected_value(truth: dict[str, Any], path: str) -> Any:
    head, _, tail = path.partition(".")
    value = truth[head][tail] if tail else truth[head]
    if value is None:
        return None
    if path in ("invoice_date", "due_date"):
        return date.fromisoformat(value)
    if path in ("subtotal", "tax_amount", "total"):
        return Decimal(value)
    return value


def actual_value(invoice: Invoice, path: str) -> Any:
    head, _, tail = path.partition(".")
    value = getattr(invoice, head)
    return getattr(value, tail) if tail else value


def same(path: str, expected: Any, actual: Any) -> bool:
    if path in ("vendor.name", "customer.name", "invoice_number", "purchase_order"):
        return match_key(expected) == match_key(actual)
    return bool(expected == actual)


@dataclass
class Case:
    name: str
    kind: str
    anomalies: list[str]
    status: str
    wrong_fields: list[str]
    reasons: list[str]
    timings: dict[str, float]
    error: str | None
    expected: list[str] = field(default_factory=list)

    @property
    def silent_error(self) -> bool:
        wrong = any(f in SILENT_FIELDS for f in self.wrong_fields)
        return self.status == "approved" and (wrong or bool(self.anomalies))

    @property
    def caught(self) -> bool:
        """Anomalie envoyée en révision avec le motif attendu (si la vérité le précise)."""
        if self.status != "needs_review":
            return False
        return all(code in self.reasons for code in self.expected)


@dataclass
class Report:
    cases: list[Case] = field(default_factory=list)
    field_total: Counter[str] = field(default_factory=Counter)
    field_correct: Counter[str] = field(default_factory=Counter)

    def add(self, case: Case, checked: dict[str, bool]) -> None:
        self.cases.append(case)
        for path, ok in checked.items():
            self.field_total[path] += 1
            self.field_correct[path] += ok

    def cases_json(self) -> list[dict[str, Any]]:
        """Résultat brut par document, pour recalculer les métriques hors du banc
        (`scripts/grille.py`) : nom = préfixe du `.truth.json`, champs vérifiés, motifs."""
        return [
            {
                "name": Path(c.name).stem,
                "status": c.status,
                "checked": {path: path not in c.wrong_fields for path in CHECKED_FIELDS},
                "issues": c.reasons,
            }
            for c in self.cases
        ]

    def summary(self) -> dict[str, Any]:
        cases = self.cases
        planted = [c for c in cases if c.anomalies]
        clean = [c for c in cases if not c.anomalies and c.status != "failed"]
        core_total = sum(self.field_total[f] for f in CORE_FIELDS)
        core_ok = sum(self.field_correct[f] for f in CORE_FIELDS)
        return {
            "documents": len(cases),
            "failed": sum(c.status == "failed" for c in cases),
            "silent_errors": sum(c.silent_error for c in cases),
            "anomaly_recall": _ratio(sum(c.caught for c in planted), len(planted)),
            "silent_error_bound": upper_bound(
                sum(c.silent_error for c in cases), sum(c.status == "approved" for c in cases)
            ),
            "core_accuracy": _ratio(core_ok, core_total),
            "clean_review_rate": _ratio(sum(c.status == "needs_review" for c in clean), len(clean)),
            "auto_approved": sum(c.status == "approved" for c in cases),
        }

    def markdown(self, title: str) -> str:
        s = self.summary()
        lines = [
            f"# {title}",
            "",
            "| Métrique | Valeur | Objectif |",
            "|---|---|---|",
            f"| Documents | {s['documents']} | |",
            f"| Erreurs silencieuses (champ principal ou IBAN) | {s['silent_errors']} | 0 |",
            "| Taux d'erreur parmi les approuvées, borne haute 95 % "
            f"| {_pct(s['silent_error_bound'])} | |",
            f"| Rappel des anomalies plantées | {_pct(s['anomaly_recall'])} | ≥ 95 % |",
            f"| Exactitude des champs principaux | {_pct(s['core_accuracy'])} | ≥ 90 % |",
            f"| Approuvées automatiquement | {s['auto_approved']} | |",
            f"| Factures propres envoyées en révision | {_pct(s['clean_review_rate'])} | suivi |",
            f"| Échecs | {s['failed']} | |",
            "",
            "## Exactitude par champ",
            "",
            "| Champ | PDF | Scan | Total |",
            "|---|---|---|---|",
        ]
        by_kind = self._accuracy_by_kind()
        for path in CHECKED_FIELDS:
            pdf = by_kind.get(("pdf", path))
            scan = by_kind.get(("scan", path))
            total = _ratio(self.field_correct[path], self.field_total[path])
            lines.append(f"| {path} | {_pct(pdf)} | {_pct(scan)} | {_pct(total)} |")
        lines += ["", "## Anomalies plantées", "", "| Anomalie | Signalées |", "|---|---|"]
        per_anomaly: dict[str, list[bool]] = defaultdict(list)
        for c in self.cases:
            for a in c.anomalies:
                per_anomaly[a].append(c.caught)
        for name, flags in sorted(per_anomaly.items()):
            lines.append(f"| {name} | {sum(flags)}/{len(flags)} |")
        reasons = Counter(
            r
            for c in self.cases
            if not c.anomalies and c.status == "needs_review"
            for r in c.reasons
        )
        lines += ["", "## Raisons de révision des factures propres", ""]
        lines += [f"- `{r}` : {n}" for r, n in reasons.most_common()] or ["- aucune"]
        lines += [
            "",
            "## Temps par facture (s)",
            "",
            "| Étape | Kind | Médiane | Max |",
            "|---|---|---|---|",
        ]
        for (step, kind), values in sorted(self._timings().items()):
            lines.append(
                f"| {step} | {kind} | {statistics.median(values):.1f} | {max(values):.1f} |"
            )
        problems = [c for c in self.cases if c.silent_error or c.status == "failed"]
        lines += ["", "## Cas à regarder", ""]
        for c in problems:
            label = "ERREUR SILENCIEUSE" if c.silent_error else "échec"
            detail = c.error or ", ".join(c.wrong_fields)
            lines.append(f"- {c.name} ({c.kind}) : {label} : {detail}")
        if not problems:
            lines.append("- aucun")
        wrong = [c for c in self.cases if c.wrong_fields and not c.silent_error]
        lines += ["", "## Champs faux rattrapés par la révision", ""]
        lines += [f"- {c.name} ({c.kind}) : {', '.join(c.wrong_fields)}" for c in wrong] or [
            "- aucun"
        ]
        return "\n".join(lines) + "\n"

    def _accuracy_by_kind(self) -> dict[tuple[str, str], float | None]:
        totals: Counter[tuple[str, str]] = Counter()
        oks: Counter[tuple[str, str]] = Counter()
        for c in self.cases:
            for path in CHECKED_FIELDS:
                totals[(c.kind, path)] += 1
                oks[(c.kind, path)] += path not in c.wrong_fields
        return {k: _ratio(oks[k], n) for k, n in totals.items()}

    def _timings(self) -> dict[tuple[str, str], list[float]]:
        out: dict[tuple[str, str], list[float]] = defaultdict(list)
        for c in self.cases:
            for step, value in c.timings.items():
                out[(step, c.kind)].append(value)
        return out


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


def evaluate(
    folder: Path,
    *,
    loader: Loader,
    extractor: Extractor,
    on_case: Callable[[Case], None] | None = None,
    limit: int | None = None,
) -> Report:
    """Traite chaque document de `folder` dans l'ordre, avec détection des doublons sur les
    factures déjà traitées du lot, et compare à son `.truth.json`."""
    report = Report()
    seen: set[tuple[str | None, str | None]] = set()
    paid: dict[str | None, set[str]] = defaultdict(set)
    paid_by: list[tuple[str | None, str | None, str]] = []
    truths = sorted(folder.glob("*.truth.json"))[:limit]
    for truth_path in truths:
        truth = json.loads(truth_path.read_text(encoding="utf-8"))
        document = folder / truth["file"]
        context = RuleContext(
            today=date.fromisoformat(truth["ref_date"]),
            is_duplicate=lambda v, n: (match_key(v), match_key(n)) in seen,
            known_ibans=lambda inv: frozenset(paid[match_key(inv.vendor.name)]) or None,
            other_vendor_ibans=lambda inv: other_vendor_ibans(paid_by, inv),
        )
        result = process_document(document, loader=loader, extractor=extractor, context=context)
        case, checked = compare(truth, result)
        if result.invoice is not None and result.status != "failed":
            seen.add(
                (match_key(result.invoice.vendor.name), match_key(result.invoice.invoice_number))
            )
        if not truth["anomalies"] and truth["vendor"]["iban"]:
            # La facture propre est approuvée (par la machine ou un humain) : son IBAN est payé.
            paid[match_key(truth["vendor"]["name"])].add(truth["vendor"]["iban"])
            vendor = truth["vendor"]
            paid_by.append(
                (match_key(vendor["name"]), match_key(vendor.get("vat_id")), vendor["iban"])
            )
        report.add(case, checked)
        if on_case:
            on_case(case)
    return report


def other_vendor_ibans(
    paid_by: list[tuple[str | None, str | None, str]], inv: Invoice
) -> frozenset[str]:
    """IBAN payés aux autres fournisseurs du lot : ni même nom, ni même n° de TVA, comme
    `Store.other_vendor_ibans` en production."""
    vendor_key = match_key(inv.vendor.name)
    vat_key = match_key(inv.vendor.vat_id)
    return frozenset(
        iban
        for name, vat, iban in paid_by
        if not (vendor_key is not None and name == vendor_key)
        and not (vat_key is not None and vat == vat_key)
    )


def compare(truth: dict[str, Any], result: Result) -> tuple[Case, dict[str, bool]]:
    # Un document en échec compte tous ses champs comme faux : sinon l'exactitude ne mesure
    # que les documents réussis et un modèle qui échoue souvent paraît meilleur.
    checked: dict[str, bool] = dict.fromkeys(CHECKED_FIELDS, False)
    if result.invoice is not None and result.status != "failed":
        for path in CHECKED_FIELDS:
            checked[path] = same(
                path, expected_value(truth, path), actual_value(result.invoice, path)
            )
    case = Case(
        name=truth["file"],
        kind="scan" if truth["scan"] else "pdf",
        anomalies=list(truth["anomalies"]),
        status=result.status,
        wrong_fields=[p for p, ok in checked.items() if not ok],
        reasons=sorted({i.code for i in result.issues if i.severity in ("error", "warning")}),
        timings=result.timings,
        error=result.error,
        expected=list(truth.get("expected_issues", [])),
    )
    return case, checked
