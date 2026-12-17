"""Réception automatique (GRILLE.md, A4) : dossier surveillé et boîte IMAP en TLS.

Deux relèves tournent dans des fils de fond de `serve`, désactivées par défaut :

- **dossier surveillé** (`INVOICE_AI_WATCH_DIR`) : sondé à intervalle fixe ; un fichier n'est pris
  que si sa taille et sa date n'ont pas bougé entre deux passages (un scanner qui écrit encore est
  laissé), puis il est déplacé dans `traités/` ou `refusés/` ;
- **boîte IMAP** (`INVOICE_AI_IMAP_*`) : TLS obligatoire (IMAPS, ou STARTTLS exigé), certificat
  et nom d'hôte vérifiés. La boîte est ouverte en lecture seule (EXAMINE, BODY.PEEK) : rien n'y est
  modifié. Le dernier UID relevé est gardé en base par boîte : un courriel n'est relu qu'une fois.

Pièces acceptées : PDF, images lues par l'OCR et XML (Factur-X, UBL, CII), signature du contenu
vérifiée, 25 Mo au plus. Le même contenu (empreinte SHA-256) ne fait qu'un document, qu'il arrive
deux fois, par courriel ou par le dossier. Un courriel sans pièce valide est journalisé par son
UID seulement (ni sujet, ni corps, ni expéditeur).

Le mot de passe IMAP ne vit qu'en mémoire : jamais en base, jamais journalisé ; une panne est
journalisée par un message fixe choisi selon le type de l'erreur, jamais par le texte de
l'exception (une réponse de serveur ou une erreur d'encodage peut recopier le mot de passe).
"""

from __future__ import annotations

import contextlib
import email
import email.policy
import hashlib
import imaplib
import logging
import ssl
import tempfile
import threading
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from email.message import Message
from pathlib import Path
from typing import Any

from invoice_ai.storage.db import DocumentRow, Store

log = logging.getLogger(__name__)

_TIFF = (b"II*\x00", b"MM\x00*")
SIGNATURES: dict[str, tuple[bytes, ...]] = {
    ".pdf": (b"%PDF-",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".tif": _TIFF,
    ".tiff": _TIFF,
    ".bmp": (b"BM",),
    ".xml": (b"<?xml", b"\xef\xbb\xbf<?xml", b"<"),
}
"""Formats reçus (dépôt, dossier, courriel) et début obligatoire de leur contenu."""
MAX_BYTES = 25 * 1024 * 1024
"""Taille maximale d'un fichier reçu."""
MAX_MESSAGE_BYTES = 40 * 1024 * 1024
"""Courriel plus gros : pas téléchargé (une pièce de 25 Mo pèse environ 34 Mo en base64)."""
MIME_SUFFIXES = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/tiff": ".tif",
    "image/bmp": ".bmp",
    "application/xml": ".xml",
    "text/xml": ".xml",
}
"""Extension donnée à une pièce jointe dont le nom n'en a pas d'acceptée."""
IGNORED_SUFFIXES = {".part", ".partial", ".crdownload", ".tmp", ".download"}
"""Fichiers en cours de téléchargement ou de copie : laissés dans le dossier, jamais déplacés."""
PROCESSED_DIR = "traités"
REFUSED_DIR = "refusés"
DEFAULT_INTERVAL = 60.0
MAX_BACKOFF = 900.0
IMAP_TIMEOUT = 30.0
_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(10)),
    *(f"LPT{i}" for i in range(10)),
}


class ReceptionError(Exception):
    """Refus de la relève, avec un message sûr (jamais de secret)."""


# --- Fichiers reçus ------------------------------------------------------------------------------


def safe_filename(name: str | None, default: str = "piece-jointe") -> str:
    """Nom affiché d'un fichier reçu : sans chemin, sans caractère de contrôle ni caractère
    interdit par Windows, sans nom réservé (CON, NUL, COM1…), 150 caractères au plus."""
    text = unicodedata.normalize("NFC", name or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = "".join(
        "_" if ch in '<>:"|?*' else ch
        for ch in text
        if unicodedata.category(ch) not in ("Cc", "Cf")
    )
    text = text.strip(" .")
    if not text:
        return default
    if text.split(".")[0].upper().rstrip(" ") in _RESERVED:
        text = "_" + text
    if len(text) > 150:
        suffix = Path(text).suffix[:10]
        text = text[: 150 - len(suffix)] + suffix
    return text


def sniffed_suffix(content: bytes) -> str:
    """Extension d'après la signature binaire (PDF, images), pour une pièce jointe sans extension
    ni type MIME utile (`application/octet-stream`) ; chaîne vide si rien ne correspond. Le XML
    n'est pas deviné : son début (« < ») est trop commun."""
    for suffix, signatures in SIGNATURES.items():
        if suffix != ".xml" and content.startswith(signatures):
            return suffix
    return ""


def refusal(name: str, content: bytes) -> str | None:
    """Raison du refus d'un fichier reçu, ou None s'il est accepté."""
    suffix = Path(name).suffix.lower()
    if suffix not in SIGNATURES:
        return "type non accepté"  # sans le suffixe : il vient du nom choisi par l'expéditeur
    if len(content) > MAX_BYTES:
        return f"fichier trop gros (max {MAX_BYTES // (1024 * 1024)} Mo)"
    if not content.startswith(SIGNATURES[suffix]):
        return f"le contenu ne correspond pas à l'extension {suffix}"
    return None


def ingest(
    store: Store, files_dir: Path, name: str, content: bytes, source: str
) -> tuple[DocumentRow, bool]:
    """Met en file un fichier reçu (déjà accepté). Renvoie (ligne, nouveau ?). Un contenu déjà
    connu n'est jamais remis en file, même s'il avait échoué : la relance est un geste humain."""
    suffix = Path(name).suffix.lower()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"recu{suffix}"
        path.write_bytes(content)
        return store.add_document(
            path, files_dir, filename=name, uploaded_by=source, requeue_failed=False
        )


# --- Relève périodique ---------------------------------------------------------------------------


def describe_error(exc: BaseException) -> str:
    """Message fixe selon le type : le texte d'une exception peut recopier un secret."""
    if isinstance(exc, ReceptionError):
        return str(exc)
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "certificat du serveur refusé (autorité ou nom d'hôte)"
    if isinstance(exc, ssl.SSLError):
        return "échec de la négociation TLS"
    if isinstance(exc, imaplib.IMAP4.error):
        return "commande refusée par le serveur (identifiants, dossier ?)"
    if isinstance(exc, TimeoutError):
        return "délai dépassé"
    if isinstance(exc, OSError):
        return "serveur injoignable ou fichier inaccessible"
    return f"erreur inattendue ({type(exc).__name__})"


class Poller:
    """Boucle de relève : une panne est journalisée et retentée, avec un délai qui s'allonge
    (jusqu'à 15 minutes) ; elle n'arrête jamais le service."""

    label = "réception"
    interval: float
    stop: threading.Event

    def poll_once(self) -> int:
        raise NotImplementedError

    def run(self) -> None:
        failures = 0
        while not self.stop.is_set():
            try:
                self.poll_once()
                failures = 0
                delay = self.interval
            except Exception as exc:  # une panne ne doit pas tuer le fil
                failures += 1
                delay = min(self.interval * (2 ** min(failures, 10)), MAX_BACKOFF)
                log.warning(
                    "%s : %s ; nouvel essai dans %.0f s", self.label, describe_error(exc), delay
                )
            self.stop.wait(delay)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="invoice-reception", daemon=True)
        thread.start()
        return thread


# --- Dossier surveillé ---------------------------------------------------------------------------


def _free_target(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    stem, suffix = Path(name).stem, Path(name).suffix
    number = 1
    while target.exists():
        number += 1
        target = directory / f"{stem} ({number}){suffix}"
    return target


@dataclass(eq=False)
class FolderPoller(Poller):
    store: Store
    files_dir: Path
    folder: Path
    interval: float = DEFAULT_INTERVAL
    stop: threading.Event = field(default_factory=threading.Event)
    _seen: dict[str, tuple[int, int]] = field(default_factory=dict, repr=False)

    label = "dossier surveillé"

    def poll_once(self) -> int:
        """Prend les fichiers stables depuis le passage précédent. Renvoie le nombre de nouveaux
        documents."""
        seen: dict[str, tuple[int, int]] = {}
        created = 0
        for path in sorted(self.folder.iterdir()):
            if self.stop.is_set():
                break
            if path.name.startswith((".", "~$")) or path.suffix.lower() in IGNORED_SUFFIXES:
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            state = (stat.st_size, stat.st_mtime_ns)
            seen[path.name] = state
            if self._seen.get(path.name) != state:
                continue  # vu pour la première fois, ou encore en train de grandir
            created += self._take(path, stat.st_size)
        self._seen = seen
        return created

    def _take(self, path: Path, size: int) -> int:
        name = safe_filename(path.name)
        if size > MAX_BYTES:
            self._move(path, REFUSED_DIR, f"fichier trop gros (max {MAX_BYTES // 2**20} Mo)")
            return 0
        try:
            content = path.read_bytes()
        except OSError:  # encore ouvert par le scanner (Windows) : au prochain passage
            return 0
        if len(content) != size:
            return 0
        reason = refusal(name, content)
        if reason is not None:
            self._move(path, REFUSED_DIR, reason)
            return 0
        row, created = ingest(self.store, self.files_dir, name, content, "dossier surveillé")
        self._move(path, PROCESSED_DIR, None)
        log.info(
            "dossier surveillé : %s %s (document %s)",
            name,
            "mis en file" if created else "déjà reçu",
            row.id,
        )
        return int(created)

    def _move(self, path: Path, directory: str, reason: str | None) -> None:
        target = _free_target(self.folder / directory, path.name)
        path.replace(target)
        if reason is not None:
            log.warning("dossier surveillé : %s refusé, %s", safe_filename(path.name), reason)


# --- Boîte IMAP ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ImapSettings:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    folder: str = "INBOX"
    security: str = "tls"
    """`tls` (IMAPS, port 993) ou `starttls` (port 143, STARTTLS exigé). Rien d'autre."""
    ca_file: Path | None = None
    """Autorité de certification en plus de celles du système (serveur interne)."""

    def __post_init__(self) -> None:
        if self.security not in ("tls", "starttls"):
            raise ValueError("IMAP : TLS obligatoire (INVOICE_AI_IMAP_SECURITY = tls ou starttls)")

    @property
    def key(self) -> str:
        """Identifiant de la boîte en base (empreinte : ni hôte ni compte en clair)."""
        return hashlib.sha256(
            f"{self.host}:{self.port}/{self.user}/{self.folder}".encode()
        ).hexdigest()[:32]


def tls_context(settings: ImapSettings) -> ssl.SSLContext:
    """Certificat et nom d'hôte vérifiés, TLS 1.2 au moins."""
    context = ssl.create_default_context(cafile=str(settings.ca_file) if settings.ca_file else None)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def connect(settings: ImapSettings) -> imaplib.IMAP4:
    """Connexion chiffrée avant tout envoi d'identifiant ; sinon, une erreur."""
    context = tls_context(settings)
    if settings.security == "tls":
        return imaplib.IMAP4_SSL(
            settings.host, settings.port, ssl_context=context, timeout=IMAP_TIMEOUT
        )
    conn = imaplib.IMAP4(settings.host, settings.port, timeout=IMAP_TIMEOUT)
    try:
        if "STARTTLS" not in conn.capabilities:
            raise ReceptionError("le serveur ne propose pas STARTTLS : connexion refusée")
        conn.starttls(context)
    except BaseException:
        conn.shutdown()
        raise
    return conn


def _login(conn: imaplib.IMAP4, settings: ImapSettings) -> None:
    """AUTHENTICATE PLAIN en UTF-8 si le serveur le propose ; sinon LOGIN, ASCII seulement."""
    if "AUTH=PLAIN" in conn.capabilities:
        secret = f"\0{settings.user}\0{settings.password}".encode()
        try:
            conn.authenticate("PLAIN", lambda _: secret)
            return
        except imaplib.IMAP4.error:
            pass  # réponse du serveur jetée : elle peut recopier le mot de passe
        raise ReceptionError("identifiants IMAP refusés par le serveur")
    if not (settings.user + settings.password).isascii():
        raise ReceptionError(
            "le serveur ne propose pas AUTH=PLAIN : identifiant et mot de passe en ASCII requis"
        )
    try:
        conn.login(settings.user, settings.password)
        return
    except imaplib.IMAP4.error:
        pass
    raise ReceptionError("identifiants IMAP refusés par le serveur")


def _attachments(message: Message) -> Iterator[tuple[str | None, str, bytes]]:
    """(nom, type MIME, contenu) des pièces jointes. Les images incrustées dans le HTML (logo de
    signature, partie non principale d'un multipart/related) ne sont pas des pièces jointes."""

    def visit(part: Message, embedded: bool) -> Iterator[tuple[str | None, str, bytes]]:
        if part.is_multipart():  # multipart/* et message/rfc822 (courriel transféré)
            related = part.get_content_type() == "multipart/related"
            for index, child in enumerate(part.get_payload()):
                if isinstance(child, Message):
                    yield from visit(child, related and index > 0)
            return
        disposition = part.get_content_disposition()
        filename = part.get_filename()
        if disposition != "attachment" and (embedded or not filename):
            return
        content = part.get_payload(decode=True)
        if isinstance(content, bytes):
            yield filename, part.get_content_type(), content

    yield from visit(message, False)


def _fetch(conn: imaplib.IMAP4, uid: int, what: str) -> list[Any]:
    typ, data = conn.uid("FETCH", str(uid), what)
    if typ != "OK":
        raise ReceptionError(f"courriel {uid} : lecture refusée par le serveur")
    return data


@dataclass(eq=False)
class MailboxPoller(Poller):
    store: Store
    files_dir: Path
    settings: ImapSettings
    interval: float = DEFAULT_INTERVAL
    stop: threading.Event = field(default_factory=threading.Event)
    connect: Callable[[ImapSettings], imaplib.IMAP4] = field(default=connect, repr=False)

    label = "réception IMAP"

    def poll_once(self) -> int:
        """Relève les courriels arrivés depuis le dernier UID connu. Renvoie le nombre de
        nouveaux documents."""
        conn = self.connect(self.settings)
        try:
            _login(conn, self.settings)
            folder = self.settings.folder
            typ, _ = conn.select(f'"{folder}"' if " " in folder else folder, readonly=True)
            if typ != "OK":
                raise ReceptionError("dossier IMAP introuvable")
            _, validity = conn.response("UIDVALIDITY")
            uidvalidity = int(validity[0]) if validity and validity[0] else 0
            cursor = self.store.mail_cursor(self.settings.key)
            last = cursor[1] if cursor and cursor[0] == uidvalidity else 0
            typ, data = conn.uid("SEARCH", "UID", f"{last + 1}:*")
            if typ != "OK":
                raise ReceptionError("recherche refusée par le serveur")
            found = data[0].split() if data and data[0] else []
            # « n:* » rend toujours le dernier message, même déjà relevé (RFC 3501).
            uids = sorted(uid for uid in map(int, found) if uid > last)
            created = 0
            for uid in uids:
                if self.stop.is_set():
                    break
                created += self._take(conn, uid)
                self.store.set_mail_cursor(self.settings.key, uidvalidity, uid)
            return created
        finally:
            with contextlib.suppress(Exception):  # connexion déjà perdue : rien à fermer
                conn.logout()

    def _take(self, conn: imaplib.IMAP4, uid: int) -> int:
        size = 0
        for item in _fetch(conn, uid, "(RFC822.SIZE)"):
            text = item if isinstance(item, bytes) else b""
            if b"RFC822.SIZE" in text:
                size = int(text.split(b"RFC822.SIZE")[1].strip(b" )").split()[0])
        if size > MAX_MESSAGE_BYTES:
            log.warning("courriel %s : trop gros (%s octets), ignoré", uid, size)
            return 0
        raw = b"".join(
            item[1] for item in _fetch(conn, uid, "(BODY.PEEK[])") if isinstance(item, tuple)
        )
        message = email.message_from_bytes(raw, policy=email.policy.default)
        accepted = created = 0
        for filename, mime, content in _attachments(message):
            name = safe_filename(filename)
            if Path(name).suffix.lower() not in SIGNATURES and mime in MIME_SUFFIXES:
                name += MIME_SUFFIXES[mime]
            if Path(name).suffix.lower() not in SIGNATURES:
                name += sniffed_suffix(content)
            reason = refusal(name, content)
            if reason is not None:
                log.info("courriel %s : pièce jointe ignorée, %s", uid, reason)
                continue
            accepted += 1
            row, new = ingest(self.store, self.files_dir, name, content, "réception IMAP")
            created += int(new)
            log.info(
                "courriel %s : pièce jointe %s (document %s)",
                uid,
                "mise en file" if new else "déjà reçue",
                row.id,
            )
        if not accepted:
            log.info("courriel %s : aucune pièce jointe valide, ignoré", uid)
        return created


# --- Configuration -------------------------------------------------------------------------------


def _number(environ: Mapping[str, str], name: str, default: float) -> float:
    text = environ.get(name, "").strip()
    if not text:
        return default
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{name} : nombre attendu") from None
    if not value > 0:
        raise ValueError(f"{name} : nombre positif attendu")
    return value


def imap_settings(environ: Mapping[str, str]) -> ImapSettings | None:
    """Boîte IMAP décrite par l'environnement ; None si `INVOICE_AI_IMAP_HOST` est vide. Jamais
    lue d'un fichier. Les messages d'erreur ne citent jamais le mot de passe."""
    host = environ.get("INVOICE_AI_IMAP_HOST", "").strip()
    if not host:
        return None
    security = environ.get("INVOICE_AI_IMAP_SECURITY", "").strip().lower() or "tls"
    if security not in ("tls", "starttls"):
        raise ValueError("IMAP : TLS obligatoire (INVOICE_AI_IMAP_SECURITY = tls ou starttls)")
    user = environ.get("INVOICE_AI_IMAP_USER", "").strip()
    password = environ.get("INVOICE_AI_IMAP_PASSWORD", "")
    if not user or not password:
        raise ValueError("IMAP : INVOICE_AI_IMAP_USER et INVOICE_AI_IMAP_PASSWORD sont requis")
    port_text = environ.get("INVOICE_AI_IMAP_PORT", "").strip()
    if port_text and not (port_text.isdigit() and 0 < int(port_text) < 65536):
        raise ValueError("INVOICE_AI_IMAP_PORT : numéro de port attendu")
    port = int(port_text) if port_text else (993 if security == "tls" else 143)
    ca_text = environ.get("INVOICE_AI_IMAP_CA_FILE", "").strip()
    return ImapSettings(
        host=host,
        port=port,
        user=user,
        password=password,
        folder=environ.get("INVOICE_AI_IMAP_FOLDER", "").strip() or "INBOX",
        security=security,
        ca_file=Path(ca_text) if ca_text else None,
    )


def receivers(environ: Mapping[str, str], store: Store, files_dir: Path) -> list[Poller]:
    """Relèves configurées (aucune par défaut). Lève ValueError si la configuration est fausse."""
    interval = _number(environ, "INVOICE_AI_RECEPTION_INTERVAL", DEFAULT_INTERVAL)
    found: list[Poller] = []
    folder = environ.get("INVOICE_AI_WATCH_DIR", "").strip()
    if folder:
        path = Path(folder)
        path.mkdir(parents=True, exist_ok=True)
        found.append(FolderPoller(store=store, files_dir=files_dir, folder=path, interval=interval))
    imap = imap_settings(environ)
    if imap is not None:
        found.append(
            MailboxPoller(store=store, files_dir=files_dir, settings=imap, interval=interval)
        )
    return found
