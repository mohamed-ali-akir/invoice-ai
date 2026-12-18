"""B4 : stabilité de l'extraction et tenue aux pannes du modèle.

- O33 : un modèle injoignable (connexion refusée, 429, 502 à 504) ne consomme pas de tentative ;
  le document reste en file et repart quand le modèle revient.
- C10 : l'attente entre deux essais croît (exponentielle bornée), mesurée avec une horloge et un
  sommeil injectés, sans dormir.
- Stabilité : température 0 et graine fixe dans la requête ; même document extrait 5 fois, même
  extraction (vrai Ollama, marqueur `llm`).
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from invoice_ai.domain.document import BBox, OcrDocument, OcrPage, OcrWord
from invoice_ai.domain.models import RawInvoice
from invoice_ai.domain.rules import RuleContext
from invoice_ai.extraction.extractor import LlmExtractor
from invoice_ai.extraction.ollama import SEED, OllamaClient
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.pipeline import Result, process_document
from invoice_ai.storage.db import MAX_ATTEMPTS, Store
from invoice_ai.synth.model import SynthInvoice
from invoice_ai.synth.raw import oracle_raw
from invoice_ai.worker import Worker, backoff_delay
from tests.test_api import REF, invoice  # noqa: F401  (fixture pytest)

Handler = Callable[[httpx.Request], httpx.Response]


def ollama_reply(content: str) -> httpx.Response:
    return httpx.Response(200, json={"message": {"role": "assistant", "content": content}})


def route_ollama(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> list[httpx.Request]:
    """Le client Ollama passe par un faux transport httpx ; renvoie les requêtes reçues."""
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def post(url: str, **kwargs: Any) -> httpx.Response:
        with httpx.Client(transport=httpx.MockTransport(recording)) as client:
            return client.post(url, **kwargs)

    def get(url: str, **kwargs: Any) -> httpx.Response:
        """Sonde de disponibilité (`/api/tags`) : même faux serveur, non comptée dans `seen`."""
        kwargs.pop("timeout", None)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return client.get(url, **kwargs)

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", get)
    return seen


class Clock:
    """Horloge injectée : avance seulement quand le test (ou le faux sommeil) le décide."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def connection_refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connexion refusée", request=request)


def timed_out(request: httpx.Request) -> httpx.Response:
    """Le modèle répond à la sonde, mais ce document dépasse le délai : trop lourd."""
    if request.url.path == "/api/tags":
        return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})
    raise httpx.ReadTimeout("délai dépassé", request=request)


def silent_model(request: httpx.Request) -> httpx.Response:
    """Plus rien ne répond, sonde comprise : une panne, pas le document."""
    raise httpx.ReadTimeout("modèle muet", request=request)


def connect_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("hôte muet", request=request)


def unavailable(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, text="model is loading")


def rate_limited(request: httpx.Request) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": "30"})


OUTAGES: dict[str, Handler] = {
    "connexion refusée": connection_refused,
    "503": unavailable,
    "429": rate_limited,
    "connexion sans réponse": connect_timeout,
    "délai dépassé, modèle muet": silent_model,
}
"""Le serveur ne sert pas : pas de tentative consommée. Un délai dépassé alors que le modèle
répond à la sonde n'en fait pas partie (relecture de #61) : un gros scan trop lent tournerait
sans fin et affamerait la file."""

ANSWER_FAILURES: dict[str, Handler] = {
    "réponse illisible": lambda r: httpx.Response(200, text="pas du JSON"),
    "délai dépassé": timed_out,
}


def make_worker(store: Store, clock: Clock) -> Worker:
    return Worker(
        store=store,
        loader=load_document_with_images,
        extractor=LlmExtractor(client=OllamaClient(base_url="http://localhost:11434")),
        model="qwen2.5:7b",
        today=lambda: REF,
        clock=clock,
    )


@pytest.mark.grille("B4", "injoignable_sans_tentative")
@pytest.mark.parametrize("outage", list(OUTAGES))
def test_unreachable_model_consumes_no_attempt(
    outage: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    inv, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    clock = Clock()
    worker = make_worker(store, clock)
    model_up = False

    def handler(request: httpx.Request) -> httpx.Response:
        if model_up:
            return ollama_reply(oracle_raw(inv).model_dump_json())
        return OUTAGES[outage](request)

    calls = route_ollama(monkeypatch, handler)
    # Bien plus de pannes que de tentatives permises : le document ne s'use pas.
    for _ in range(MAX_ATTEMPTS * 3):
        assert worker.process_one()
        current = store.get(row.id)
        assert current is not None
        assert current.status == "queued", (outage, current)
        assert current.attempts == 0, (outage, current)
        assert current.error and "Ollama" in current.error, current
        assert not worker.process_one()  # pas avant son heure de reprise
        clock.advance(3600)
    assert len(calls) == MAX_ATTEMPTS * 3

    model_up = True
    assert worker.process_one()
    final = store.get(row.id)
    assert final is not None and final.status not in ("queued", "failed"), final
    assert final.attempts == 1


@pytest.mark.grille("B4", "injoignable_sans_tentative")
def test_invalid_model_output_still_consumes_an_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    _, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    worker = make_worker(store, Clock())
    route_ollama(monkeypatch, lambda r: ollama_reply('{"invoice_number": ['))
    assert worker.process_one()
    final = store.get(row.id)
    assert final is not None and final.status == "failed" and final.attempts == 1, final
    assert final.error and "réponse invalide" in final.error


@pytest.mark.grille("B4", "injoignable_sans_tentative")
@pytest.mark.parametrize("failure", list(ANSWER_FAILURES))
def test_unreadable_answer_or_timeout_counts_and_ends_in_failure(
    failure: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    """Une réponse illisible ou un délai dépassé n'est pas une panne du réseau : le document use
    une tentative, et finit en échec au lieu de tourner sans fin."""
    _, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    clock = Clock()
    worker = make_worker(store, clock)
    route_ollama(monkeypatch, ANSWER_FAILURES[failure])
    for _ in range(MAX_ATTEMPTS):
        assert worker.process_one()
        clock.advance(3600)
    final = store.get(row.id)
    assert final is not None and final.status == "failed" and final.attempts == MAX_ATTEMPTS


@pytest.mark.grille("B4", "attente_croissante")
def test_backoff_doubles_and_is_bounded() -> None:
    delays = [backoff_delay(n, base=10.0, cap=300.0) for n in range(1, 9)]
    assert delays == [10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0, 300.0]
    assert backoff_delay(10_000, base=10.0, cap=300.0) == 300.0  # pas de débordement


@pytest.mark.grille("B4", "attente_croissante")
def test_worker_waits_longer_between_each_try(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    """La boucle du travailleur, avec horloge et sommeil injectés : les essais d'un modèle en
    panne s'espacent (10, 20, 40, 80 s…), jusqu'au plafond, sans jamais dormir pour de vrai."""
    _, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    clock = Clock()
    worker = make_worker(store, clock)
    worker.retry_delay, worker.retry_max_delay = 10.0, 60.0
    tries: list[datetime] = []
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        tries.append(clock())
        if len(tries) >= 7:
            worker.stop.set()
        raise httpx.ConnectError("connexion refusée", request=request)

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.advance(seconds)

    route_ollama(monkeypatch, handler)
    worker.sleep = sleep
    worker.run(poll_seconds=1.0)

    gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(tries)]
    assert gaps == [10.0, 20.0, 40.0, 60.0, 60.0, 60.0], gaps
    assert slept and all(s == 1.0 for s in slept)  # le sommeil injecté a servi, rien d'autre
    final = store.get(row.id)
    assert final is not None and final.attempts == 0 and final.status == "queued"


@pytest.mark.grille("B4", "attente_croissante")
def test_attempt_consuming_failures_also_back_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    """Panne qui use une tentative (réponse illisible) : le délai de reprise croît aussi."""
    _, path = invoice
    store = Store(tmp_path / "db.sqlite3")
    row, _ = store.add_document(path, tmp_path / "files")
    clock = Clock()
    worker = make_worker(store, clock)
    worker.retry_delay, worker.retry_max_delay = 10.0, 300.0
    route_ollama(monkeypatch, lambda r: httpx.Response(200, text="pas du JSON"))
    waits = []
    for _ in range(MAX_ATTEMPTS - 1):
        start = clock()
        assert worker.process_one()
        current = store.get(row.id)
        assert current is not None and current.status == "queued"
        with store.connect() as db:
            (retry_after,) = db.execute(
                "SELECT retry_after FROM documents WHERE id = ?", (row.id,)
            ).fetchone()
        waits.append((datetime.fromisoformat(retry_after) - start).total_seconds())
        clock.advance(3600)
    assert waits == [10.0, 20.0], waits


@pytest.mark.grille("B4", "injoignable_sans_tentative")
@pytest.mark.parametrize(
    ("configured", "served", "expected"),
    [
        ("qwen2.5", "qwen2.5:latest", True),
        ("qwen2.5:latest", "qwen2.5:latest", True),
        ("qwen2.5:7b", "qwen2.5:7b", True),
        ("qwen2.5:latest", "qwen2.5", True),
        ("qwen2.5:7b", "qwen2.5:latest", False),
        ("qwen2.5", "qwen2.5:7b", False),
        ("llama3", "qwen2.5:latest", False),
    ],
)
def test_probe_ignores_the_implicit_latest_tag(
    configured: str, served: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3e relecture de #61 : un modèle configuré sans étiquette (« qwen2.5 ») est servi sous
    « qwen2.5:latest ». Une sonde à nom exact serait toujours fausse : chaque délai dépassé
    passerait pour une panne et un gros scan tournerait sans fin."""
    route_ollama(monkeypatch, lambda r: httpx.Response(200, json={"models": [{"name": served}]}))
    client = OllamaClient(base_url="http://localhost:11434", model=configured)
    assert client.is_available() is expected
    assert (client.status() == "ok") is expected


def test_ollama_request_pins_temperature_and_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sans Ollama : la requête porte température 0 et une graine fixe, à chaque appel."""
    seen = route_ollama(monkeypatch, lambda r: ollama_reply("{}"))
    client = OllamaClient(base_url="http://localhost:11434")
    client.chat([{"role": "user", "content": "a"}], {})
    client.chat([{"role": "user", "content": "b"}], {})
    options = [json.loads(request.content)["options"] for request in seen]
    assert all(o["temperature"] == 0 for o in options), options
    assert all(o["seed"] == SEED for o in options), options
    assert isinstance(SEED, int) and SEED > 0


@pytest.mark.llm
@pytest.mark.grille("B4", "stabilite")
def test_same_document_five_times_gives_the_same_extraction(
    invoice: tuple[SynthInvoice, Path],  # noqa: F811
) -> None:
    client = OllamaClient()
    if not client.is_available():
        pytest.skip(f"Ollama ou le modèle {client.model} indisponible")
    _, path = invoice
    document = load_document_with_images(path).document
    extractor = LlmExtractor(client=client)
    runs: list[RawInvoice] = [extractor.extract(document) for _ in range(5)]
    dumps = [r.model_dump_json() for r in runs]
    assert len(set(dumps)) == 1, dumps
    assert runs[0].invoice_number  # une vraie extraction, pas cinq réponses vides


# --- inv-0050 : l'erreur silencieuse d'eval-4 ---------------------------------------------------
#
# Reproduite le 18/12/2026 en rejouant l'évaluation par lot avec le code de l'eval-4 (même lot,
# même ordre, Tesseract du dépôt) : le modèle recopie « N° TVA : FR61710562620 » comme numéro de
# facture, le vrai numéro (F03065) étant illisible au scan. La valeur figure telle quelle dans le
# document (ancrage parfait) ; dans le lot, l'IBAN du fournisseur est déjà payé (factures propres
# précédentes), donc aucun avertissement : approuvée. Rejouée seule, la même sortie partait en
# révision pour une autre raison (`new_vendor_iban`). Cause et preuves : JOURNAL.md, B4.

INV0050 = Path(__file__).parent / "data" / "inv0050_eval4.json"


def inv0050_document(data: dict[str, Any]) -> OcrDocument:
    pages = tuple(
        OcrPage(
            page["number"],
            page["width"],
            page["height"],
            tuple(
                OcrWord(w["text"], w["confidence"], BBox(**w["bbox"]), w["line"])
                for w in page["words"]
            ),
        )
        for page in data["document"]["pages"]
    )
    return OcrDocument(data["document"]["source"], data["document"]["kind"], pages)


class ReplayedOutput:
    """Rejoue la sortie brute capturée du modèle, sans Ollama."""

    def __init__(self, content: str) -> None:
        self.content = content

    def extract(self, document: OcrDocument) -> RawInvoice:
        return RawInvoice.model_validate_json(self.content)


def replay_inv0050(content: str | None = None) -> Result:
    data = json.loads(INV0050.read_text(encoding="utf-8"))
    paid = frozenset(data["ibans_deja_payes"])
    context = RuleContext(
        today=date.fromisoformat(data["ref_date"]),
        is_duplicate=lambda vendor, number: False,
        known_ibans=lambda inv: paid,  # contexte du lot : IBAN déjà payé au fournisseur
    )
    document = inv0050_document(data)
    return process_document(
        Path("inv-0050.png"),
        loader=lambda path: document,
        extractor=ReplayedOutput(content or data["sortie_brute_du_modele"]),
        context=context,
    )


@pytest.mark.grille("B4", "inv0050")
def test_inv0050_wrong_invoice_number_goes_to_review() -> None:
    data = json.loads(INV0050.read_text(encoding="utf-8"))
    result = replay_inv0050()
    assert result.raw is not None and result.raw.invoice_number == "N° TVA : FR61710562620"
    assert result.raw.invoice_number != data["verite_invoice_number"]
    # L'ancrage seul ne pouvait rien voir : la valeur est écrite telle quelle dans le document.
    assert result.evidence["invoice_number"].match == 1.0
    assert result.status == "needs_review", [i.code for i in result.issues]
    suspect = [i for i in result.issues if i.code == "invoice_number_suspect"]
    assert suspect and suspect[0].field == "invoice_number" and suspect[0].severity == "error"


@pytest.mark.grille("B4", "inv0050")
def test_inv0050_without_the_label_is_still_caught() -> None:
    """Variante : le modèle ne garde que le n° de TVA du fournisseur, sans son étiquette."""
    data = json.loads(INV0050.read_text(encoding="utf-8"))
    raw = json.loads(data["sortie_brute_du_modele"])
    raw["invoice_number"] = "FR61710562620"
    result = replay_inv0050(json.dumps(raw))
    assert result.status == "needs_review"
    assert any(i.code == "invoice_number_suspect" for i in result.issues)


@pytest.mark.grille("B4", "inv0050")
def test_a_real_invoice_number_is_not_suspect() -> None:
    data = json.loads(INV0050.read_text(encoding="utf-8"))
    for number in ("F03065", "2026-01316", "FA-2026-0042", "INV/FR/118"):
        raw = json.loads(data["sortie_brute_du_modele"])
        raw["invoice_number"] = number
        result = replay_inv0050(json.dumps(raw))
        assert not any(i.code == "invoice_number_suspect" for i in result.issues), number
