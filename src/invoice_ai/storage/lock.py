"""Une seule instance du service par dossier de données (O35).

Deux serveurs sur la même base feraient tourner deux jeux de travailleurs et deux surveillances :
la base resterait cohérente (transactions), mais la file, les alertes et l'arrêt progressif ne
seraient plus maîtrisés. Le verrou est un verrou du système sur `invoice-ai.lock` : il tombe avec
le processus, même tué, donc pas de fichier orphelin à effacer à la main.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LOCK_NAME = "invoice-ai.lock"


class InstanceLocked(RuntimeError):
    """Une autre instance tient déjà ce dossier de données."""


def _try_lock(fd: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def instance_lock(data: Path) -> Iterator[None]:
    data.mkdir(parents=True, exist_ok=True)
    path = data / LOCK_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd):
            raise InstanceLocked(f"une instance d'invoice-ai tourne déjà sur {data}")
        try:
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())
            os.lseek(fd, 0, os.SEEK_SET)
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)
