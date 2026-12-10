"""Sessions signées (HMAC-SHA256) et garde-fous HTTP : hôte autorisé, origine des requêtes.

Le cookie de session porte le nom d'utilisateur et une date d'expiration, signés avec une clé
gardée dans la base. Il est `HttpOnly` et `SameSite=Strict` : un autre site ne peut ni le lire ni
le faire envoyer avec un formulaire. Le contrôle d'origine refuse en plus tout POST dont l'en-tête
`Origin` (ou, à défaut, `Referer`) désigne un autre hôte.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import datetime, timedelta
from urllib.parse import urlsplit

SESSION_COOKIE = "invoice_ai_session"
SESSION_LIFETIME = timedelta(hours=10)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def sign_session(secret: bytes, username: str, now: datetime) -> str:
    expires = int((now + SESSION_LIFETIME).timestamp())
    name = base64.urlsafe_b64encode(username.encode()).decode()
    payload = f"{name}.{expires}"
    return f"{payload}.{_mac(secret, payload)}"


def read_session(secret: bytes, token: str, now: datetime) -> str | None:
    """Nom d'utilisateur si le jeton est intact et non expiré, sinon None."""
    try:
        name, expires, mac = token.split(".")
        if not hmac.compare_digest(mac, _mac(secret, f"{name}.{expires}")):
            return None
        if int(expires) < now.timestamp():
            return None
        return base64.urlsafe_b64decode(name.encode()).decode()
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
