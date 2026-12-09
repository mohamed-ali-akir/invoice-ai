from datetime import date
from pathlib import Path

from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.models import RawInvoice
from invoice_ai.evaluation import evaluate
from invoice_ai.extraction.extractor import ExtractionError
from invoice_ai.synth import generate
from tests.helpers import OracleExtractor, text_layer

REF = date(2026, 6, 15)


def test_oracle_extraction_scores_perfectly(tmp_path: Path) -> None:
    generate(16, tmp_path, seed=9, scan_ratio=0.0, anomaly_ratio=0.5, ref_date=REF)
    report = evaluate(tmp_path, loader=text_layer, extractor=OracleExtractor())
    summary = report.summary()
    assert summary["silent_errors"] == 0
    assert summary["anomaly_recall"] == 1.0
    assert summary["core_accuracy"] == 1.0
    assert summary["clean_review_rate"] == 0.0
    assert "| Erreurs silencieuses | 0 | 0 |" in report.markdown("t")


class NoAmounts(OracleExtractor):
    """Extracteur qui ne trouve aucun montant : le total, champ principal, manque."""

    def extract(self, document: OcrDocument) -> RawInvoice:
        raw = super().extract(document)
        return raw.model_copy(update={"total": None, "subtotal": None, "tax_amount": None})


def test_missing_core_field_is_counted_and_reviewed(tmp_path: Path) -> None:
    generate(4, tmp_path, seed=9, scan_ratio=0.0, anomaly_ratio=0.0, ref_date=REF)
    report = evaluate(tmp_path, loader=text_layer, extractor=NoAmounts())
    summary = report.summary()
    assert summary["silent_errors"] == 0
    assert summary["core_accuracy"] < 1.0
    assert all(c.status == "needs_review" for c in report.cases)


class AlwaysFails:
    def extract(self, document: OcrDocument) -> RawInvoice:
        raise ExtractionError("modèle indisponible")


def test_failed_documents_count_as_wrong_fields(tmp_path: Path) -> None:
    generate(3, tmp_path, seed=9, scan_ratio=0.0, anomaly_ratio=0.0, ref_date=REF)
    summary = evaluate(tmp_path, loader=text_layer, extractor=AlwaysFails()).summary()
    assert summary["failed"] == 3
    assert summary["core_accuracy"] == 0.0
