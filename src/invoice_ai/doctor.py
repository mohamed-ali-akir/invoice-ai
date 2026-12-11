"""Diagnostic de l'installation (`invoice-ai doctor`) : tout ce qui empêche le service de
traiter une facture, vérifié avant qu'un client ne s'en aperçoive.

Chaque point dit s'il est bon, s'il bloque, et quoi faire. Les accès au système (processus, réseau,
disque, horloge) sont injectés : les tests fabriquent des environnements cassés sans casser la
machine.
"""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx

from invoice_ai.extraction.ollama import OllamaClient
from invoice_ai.ocr.settings import TesseractSettings

GIB = 1024**3
BLOCKING_FREE = 1 * GIB
WARNING_FREE = 5 * GIB
CLOCK_TOLERANCE = timedelta(minutes=5)
EARLIEST_SANE = datetime(2025, 1, 1, tzinfo=UTC)


class _Usage(Protocol):
    @property
    def free(self) -> int: ...


@dataclass(frozen=True)
class Environment:
    data: Path
    tesseract: TesseractSettings
    ollama: OllamaClient
    now: Callable[[], datetime]
    run: Callable[..., subprocess.CompletedProcess[str]]
    http_get: Callable[..., httpx.Response]
    disk_usage: Callable[[Path], _Usage]


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    blocking: bool = True
    """Faux : un avertissement (le service tourne, mais il faut agir bientôt)."""


@dataclass(frozen=True)
class Report:
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return all(c.ok or not c.blocking for c in self.checks)


def _tesseract(env: Environment) -> Check:
    try:
        done = env.run(
            [env.tesseract.binary, "--version"], capture_output=True, text=True, timeout=15
        )
    except (FileNotFoundError, PermissionError):
        return Check("tesseract", False, f"binaire introuvable : {env.tesseract.binary}")
    except subprocess.TimeoutExpired:
        return Check("tesseract", False, "ne répond pas en 15 s")
    first = (done.stdout or done.stderr).strip().splitlines()[:1]
    if done.returncode != 0:
        return Check("tesseract", False, f"code {done.returncode} : {' '.join(first)}")
    return Check("tesseract", True, " ".join(first) or "présent")


def _ocr_models(env: Environment) -> Check:
    folder = env.tesseract.tessdata
    langs = [lang for lang in env.tesseract.lang.split("+") if lang]
    if folder is None:
        # Modèles livrés avec Tesseract : on lui demande ses langues.
        try:
            done = env.run(
                [env.tesseract.binary, "--list-langs"], capture_output=True, text=True, timeout=15
            )
        except (OSError, subprocess.TimeoutExpired):
            return Check("modeles_ocr", False, "langues de Tesseract non lisibles")
        known = {line.strip() for line in (done.stdout + done.stderr).splitlines()}
        missing = [lang for lang in langs if lang not in known]
        if missing:
            return Check(
                "modeles_ocr",
                False,
                f"modèles absents de Tesseract : {', '.join(missing)} (scripts/setup_tessdata.py)",
            )
        return Check("modeles_ocr", True, f"{', '.join(langs)} (modèles de Tesseract)")
    missing = [lang for lang in langs if not (folder / f"{lang}.traineddata").is_file()]
    if missing:
        return Check(
            "modeles_ocr",
            False,
            f"modèles absents dans {folder} : {', '.join(missing)} (scripts/setup_tessdata.py)",
        )
    return Check("modeles_ocr", True, f"{', '.join(langs)} dans {folder}")


def _ollama(env: Environment) -> tuple[Check, Check]:
    url = env.ollama.base_url
    try:
        response = env.http_get(f"{url}/api/tags", timeout=3)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        names = {m["name"] for m in response.json().get("models", [])}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        reason = type(exc).__name__
        return (
            Check("ollama", False, f"injoignable à {url} ({reason})"),
            Check("modele", False, "non vérifiable : Ollama injoignable"),
        )
    model = env.ollama.model
    model_check = (
        Check("modele", True, model)
        if model in names
        else Check("modele", False, f"{model} absent : ollama pull {model}")
    )
    return Check("ollama", True, url), model_check


def _rights(env: Environment) -> Check:
    try:
        env.data.mkdir(parents=True, exist_ok=True)
        probe = env.data / ".doctor-ecriture"
        probe.write_bytes(b"ok")
        probe.unlink()
    except OSError as exc:
        return Check("droits", False, f"écriture impossible dans {env.data} : {exc.strerror}")
    return Check("droits", True, f"écriture possible dans {env.data}")


def _disk(env: Environment) -> Check:
    free = env.disk_usage(env.data).free
    text = f"{free / GIB:.1f} Go libres"
    if free < BLOCKING_FREE:
        return Check("disque", False, f"{text} : moins de 1 Go")
    if free < WARNING_FREE:
        return Check("disque", False, f"{text} : moins de 5 Go", blocking=False)
    return Check("disque", True, text)


def _latest_stamp(database: Path) -> datetime | None:
    if not database.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
            row = db.execute("SELECT MAX(updated_at) FROM documents").fetchone()
    except sqlite3.Error:
        return None
    return datetime.fromisoformat(row[0]) if row and row[0] else None


def _clock(env: Environment) -> Check:
    now = env.now()
    if now < EARLIEST_SANE:
        return Check("horloge", False, f"horloge système au {now:%d/%m/%Y} : à régler")
    latest = _latest_stamp(env.data / "invoice-ai.sqlite3")
    if latest is not None and now + CLOCK_TOLERANCE < latest:
        return Check(
            "horloge",
            False,
            f"horloge en retard : la base contient une écriture du {latest.isoformat()}",
        )
    return Check("horloge", True, now.isoformat(timespec="seconds"))


def run_doctor(env: Environment) -> Report:
    ollama, model = _ollama(env)
    checks = (
        _tesseract(env),
        _ocr_models(env),
        ollama,
        model,
        _rights(env),
        _disk(env),
        _clock(env),
    )
    return Report(checks)


def startup_report(env: Environment) -> Report:
    """Contrôle fait par `serve` au démarrage. Ollama ou le modèle absent n'empêchent pas de
    démarrer (le modèle se télécharge souvent après le premier lancement) : le service tourne en
    mode dégradé, `/health` répond 503 et dit pourquoi. Tout le reste bloque."""
    checks = tuple(
        Check(c.name, c.ok, c.detail, blocking=False) if c.name in ("ollama", "modele") else c
        for c in run_doctor(env).checks
    )
    return Report(checks)


def describe(report: Report) -> Sequence[str]:
    lines = []
    for check in report.checks:
        mark = "ok" if check.ok else ("BLOQUANT" if check.blocking else "attention")
        lines.append(f"[{mark:9}] {check.name:12} {check.detail}")
    lines.append("tout est prêt" if report.ok else "au moins un point bloque le service")
    return lines


def system_environment(data: Path, **overrides: Any) -> Environment:
    import shutil

    from invoice_ai.ocr.settings import load_settings

    return Environment(
        data=data,
        tesseract=load_settings(),
        ollama=OllamaClient(),
        now=lambda: datetime.now(UTC),
        run=subprocess.run,
        http_get=httpx.get,
        disk_usage=lambda path: shutil.disk_usage(path if path.exists() else path.parent),
        **overrides,
    )
