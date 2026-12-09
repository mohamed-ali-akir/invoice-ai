import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from invoice_ai.domain.document import OcrDocument
from invoice_ai.domain.models import RawInvoice
from invoice_ai.domain.rules import RuleContext
from invoice_ai.extraction.extractor import ExtractionError
from invoice_ai.pipeline import process_document
from invoice_ai.synth import generate
from tests.helpers import OracleExtractor, text_layer

REF = date(2026, 6, 15)
CTX = RuleContext(today=REF)


@pytest.fixture(scope="module")
def pdfs(tmp_path_factory: pytest.TempPathFactory) -> list[Path]:
    out = tmp_path_factory.mktemp("pipe")
    files = generate(12, out, seed=4, scan_ratio=0.0, anomaly_ratio=0.5, ref_date=REF)
    return [f.document for f in files]


def truth(path: Path) -> dict[str, Any]:
    return json.loads(path.with_suffix(".truth.json").read_text(encoding="utf-8"))


def test_clean_invoices_are_approved_and_anomalies_reviewed(pdfs: list[Path]) -> None:
    for path in pdfs:
        result = process_document(path, loader=text_layer, extractor=OracleExtractor(), context=CTX)
        planted = truth(path)["anomalies"]
        if not planted or planted == ["duplicate"]:
            # « duplicate » a besoin de l'historique (stockage, J5) : ici, la facture est saine.
            assert result.status == "approved", (path.name, result.issues)
        else:
            assert result.status == "needs_review", (path.name, planted)
        assert set(result.timings) == {"ocr", "extraction"}


def test_invented_value_sends_to_review(pdfs: list[Path]) -> None:
    clean = next(p for p in pdfs if not truth(p)["anomalies"])
    result = process_document(
        clean,
        loader=text_layer,
        extractor=OracleExtractor(tamper={"invoice_number": "INV-99999"}),
        context=CTX,
    )
    assert result.status == "needs_review"
    assert ("not_grounded", "invoice_number") in {(i.code, i.field) for i in result.issues}
    assert result.field_confidence()["invoice_number"] < 0.9


class Failing:
    def extract(self, document: OcrDocument) -> RawInvoice:
        raise ExtractionError("réponse invalide")


def test_failures_are_reported_not_raised(pdfs: list[Path], tmp_path: Path) -> None:
    broken = process_document(
        tmp_path / "absent.pdf", loader=text_layer, extractor=OracleExtractor(), context=CTX
    )
    assert broken.status == "failed" and broken.error
    failed = process_document(pdfs[0], loader=text_layer, extractor=Failing(), context=CTX)
    assert failed.status == "failed" and "extraction" in (failed.error or "")
