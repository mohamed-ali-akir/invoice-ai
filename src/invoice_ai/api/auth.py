"""Sessions signées (HMAC-SHA256) et garde-fous HTTP : hôte autorisé, origine des requêtes.

Le cookie de session porte le nom d'utilisateur, la version de session du compte et une date
d'expiration, signés avec une clé gardée dans un fichier à part de la base (une copie de la base
ne permet pas de forger une session). Changer le mot de passe, le rôle ou désactiver le compte
incrémente la version : les sessions ouvertes tombent aussitôt. Le cookie est `HttpOnly` et
`SameSite=Strict` ; le contrôle d'origine refuse en plus tout POST dont l'en-tête `Origin` (ou, à
défaut, `Referer`) désigne un autre hôte.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SESSION_COOKIE = "invoice_ai_session"
SESSION_LIFETIME = timedelta(hours=10)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SECRET_BYTES = 32


def load_secret(path: Path) -> bytes:
    """Clé de signature : lue dans `path`, créée au premier démarrage (lecture par le seul
    propriétaire là où le système le permet)."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return load_secret(path)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(secrets.token_hex(SECRET_BYTES))
    secret = bytes.fromhex(path.read_text(encoding="ascii").strip())
    if len(secret) < SECRET_BYTES:
        raise ValueError(f"clé de session trop courte dans {path}")
    return secret


@dataclass(frozen=True)
class Session:
    username: str
    version: int


def sign_session(secret: bytes, session: Session, now: datetime) -> str:
    expires = int((now + SESSION_LIFETIME).timestamp())
    name = base64.urlsafe_b64encode(session.username.encode()).decode()
    payload = f"{name}.{session.version}.{expires}"
    return f"{payload}.{_mac(secret, payload)}"


def read_session(secret: bytes, token: str, now: datetime) -> Session | None:
    """Session si le jeton est intact et non expiré, sinon None."""
    try:
        name, version, expires, mac = token.split(".")
        if not hmac.compare_digest(mac, _mac(secret, f"{name}.{version}.{expires}")):
            return None
        if int(expires) < now.timestamp():
            return None
        return Session(base64.urlsafe_b64decode(name.encode()).decode(), int(version))
    except (ValueError, UnicodeDecodeError):
        return None


def _mac(secret: bytes, payload: str) -> str:
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def same_origin(host: str | None, origin: str | None, referer: str | None) -> bool:
    """Une requête qui modifie quelque chose doit venir de l'application elle-même.

    Sans `Origin` ni `Referer` (client en ligne de commande), la requête passe : elle devra de toute
    façon présenter un cookie de session, qu'un site tiers ne peut pas joindre (`SameSite=Strict`).
    """
    source = origin or referer
    if not source:
        return True
    return bool(host) and urlsplit(source).netloc == host


def safe_next(target: str | None) -> str:
    """Redirection après connexion : seulement un chemin local, jamais une URL externe."""
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return "/"


@dataclass
class LoginThrottle:
    """Après `max_failures` échecs pour un même identifiant, refuse les essais pendant `lockout`.

    En mémoire : un redémarrage remet les compteurs à zéro, ce qui reste acceptable pour un
    service interne (le but est de rendre une attaque par essais lente, pas impossible)."""

    max_failures: int = 5
    lockout: timedelta = timedelta(minutes=15)
    max_ip_failures: int = 20
    """Échecs tolérés pour une même adresse IP, tous comptes confondus (essais en rafale)."""
    global_alert: int = 50
    """Échecs, tous comptes et adresses confondus, au-delà desquels une alerte est journalisée."""
    _global: list[datetime] = field(default_factory=list)
    _alerted: bool = False
    max_tracked: int = 10_000
    """Identifiants suivis au plus : des noms au hasard ne font pas grossir la mémoire sans fin."""
    _failures: dict[str, list[datetime]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def attempt(self, username: str, now: datetime, ip: str | None = None) -> bool:
        """Réserve un essai, compté comme un échec jusqu'à `succeeded`. Faux si le compte ou
        l'adresse IP est bloqué. Test et réservation sous verrou : des requêtes parallèles ne
        passent pas toutes."""
        limits = [(username.casefold(), self.max_failures)]
        if ip:
            limits.append((f"ip:{ip}", self.max_ip_failures))
        with self._lock:
            recents = []
            for key, limit in limits:
                recent = [t for t in self._failures.get(key, []) if now - t < self.lockout]
                self._failures[key] = recent
                if len(recent) >= limit:
                    return False
                recents.append(recent)
            for (key, _), recent in zip(limits, recents, strict=True):
                self._failures[key] = [*recent, now]
            if len(self._failures) > self.max_tracked:
                self._forget(now)
            return True

    def succeeded(self, username: str, ip: str | None = None) -> None:
        """Connexion réussie : efface les échecs du compte et rend l'essai réservé à l'adresse."""
        with self._lock:
            self._failures.pop(username.casefold(), None)
            if ip and self._failures.get(f"ip:{ip}"):
                self._failures[f"ip:{ip}"].pop()

    def failed(self, now: datetime) -> None:
        """Compte un échec global ; alerte une fois quand le seuil est franchi sur `lockout`."""
        with self._lock:
            self._global = [t for t in self._global if now - t < self.lockout]
            if not self._global:
                self._alerted = False
            self._global.append(now)
            if len(self._global) >= self.global_alert and not self._alerted:
                self._alerted = True
                log.error(
                    "alerte : %d échecs de connexion en %d minutes, toutes adresses confondues",
                    len(self._global),
                    int(self.lockout.total_seconds() // 60),
                )

    def tracked(self) -> int:
        return len(self._failures)

    def _forget(self, now: datetime) -> None:
        """Oublie les échecs expirés, puis, s'il le faut, les identifiants les plus anciens."""
        for key in [k for k, times in self._failures.items() if now - times[-1] >= self.lockout]:
            del self._failures[key]
        excess = len(self._failures) - self.max_tracked
        if excess > 0:
            oldest = sorted(self._failures, key=lambda k: self._failures[k][-1])[:excess]
            for key in oldest:
                del self._failures[key]
