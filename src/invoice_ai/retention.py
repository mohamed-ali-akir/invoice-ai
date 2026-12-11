"""Rétention des données (RGPD, O18) : purge automatique et suppression sur demande.

Deux durées :
- **données de travail** (texte OCR, images des pages, sortie brute du modèle, boîtes des mots,
  message d'erreur) : utiles à la révision, plus après. Effacées `work_days` après la dernière
  modification d'un document approuvé ou en échec ;
- **pièce comptable** (fichier reçu et facture structurée) : à conserver dix ans (art. L123-22 du
  code de commerce). Effacée au terme de `legal_years`.

Le journal chaîné et les corrections restent : ils prouvent qui a décidé quoi, et la base refuse de
les modifier. `docs/rgpd/registre-des-traitements.md` le dit.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from invoice_ai.storage.db import Store

log = logging.getLogger(__name__)

PURGE_INTERVAL = 24 * 3600.0


class ErasureRefused(Exception):
    """Suppression demandée mais impossible (pièce comptable exportée, motif absent)."""


@dataclass(frozen=True)
class RetentionPolicy:
    work_days: int = 90
    legal_years: int = 10

    def __post_init__(self) -> None:
        if self.work_days < 1 or self.legal_years < 10:
            raise ValueError("données de travail : 1 jour au moins ; pièces : 10 ans au moins")


@dataclass
class PurgeReport:
    work: list[int] = field(default_factory=list)
    erased: list[int] = field(default_factory=list)


def _remove_files(files_dir: Path, document_id: int, path: str | None) -> None:
    for image in files_dir.glob(f"{document_id}-p*.jpg"):
        image.unlink(missing_ok=True)
    if path:
        Path(path).unlink(missing_ok=True)


def years_before(moment: datetime, years: int) -> datetime:
    """Même jour, `years` ans plus tôt (un 29 février devient un 28)."""
    try:
        return moment.replace(year=moment.year - years)
    except ValueError:
        return moment.replace(year=moment.year - years, day=28)


def purge(store: Store, files_dir: Path, policy: RetentionPolicy, now: datetime) -> PurgeReport:
    report = PurgeReport()
    legal_cutoff = years_before(now, policy.legal_years)
    for document_id in store.legal_purge_candidates(legal_cutoff.isoformat(timespec="seconds")):
        path = store.erase(document_id, f"conservation légale de {policy.legal_years} ans échue")
        _remove_files(files_dir, document_id, path)
        report.erased.append(document_id)
    work_cutoff = (now - timedelta(days=policy.work_days)).isoformat(timespec="seconds")
    for document_id in store.work_purge_candidates(work_cutoff):
        store.wipe_work_data(document_id)
        _remove_files(files_dir, document_id, None)
        report.work.append(document_id)
    return report


def erase_on_request(
    store: Store, files_dir: Path, document_id: int, *, reason: str, by: str
) -> None:
    """Suppression demandée (document déposé par erreur, personne concernée). Une facture déjà
    exportée en comptabilité est une pièce à conserver : refus, la durée légale s'applique."""
    if not reason.strip() or not by.strip():
        raise ErasureRefused("une suppression exige un motif et son auteur")
    if store.get(document_id) is None:
        raise ErasureRefused(f"document {document_id} inconnu")
    if store.is_exported(document_id):
        raise ErasureRefused(
            f"document {document_id} : facture exportée en comptabilité, à conserver dix ans"
        )
    path = store.erase(document_id, f"supprimé à la demande, par {by.strip()} : {reason.strip()}")
    _remove_files(files_dir, document_id, path)


@dataclass
class RetentionWorker:
    store: Store
    files_dir: Path
    policy: RetentionPolicy
    stop: threading.Event = field(default_factory=threading.Event)

    def run(self, interval: float = PURGE_INTERVAL) -> None:
        while True:
            try:
                report = purge(self.store, self.files_dir, self.policy, datetime.now(UTC))
                if report.work or report.erased:
                    log.info(
                        "rétention : %s purgé(s), %s effacé(s)",
                        len(report.work),
                        len(report.erased),
                    )
            except Exception:
                log.exception("rétention : purge en échec, nouvel essai plus tard")
            if self.stop.wait(interval):
                return

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="invoice-retention", daemon=True)
        thread.start()
        return thread
