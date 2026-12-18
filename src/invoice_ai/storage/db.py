"""Stockage SQLite : documents, résultats d'extraction, corrections humaines, journal.

La table `documents` sert aussi de file de traitement (colonne `status`) : un travailleur réclame
le plus ancien document `queued` dans une seule requête `UPDATE … RETURNING`, ce qui reste sûr
avec plusieurs travailleurs. Une connexion par opération : simple et sans partage entre threads.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from invoice_ai.domain.approval import (
    IDENTITY_FIELDS,
    approval_complete,
    approvals_needed,
    fraud_flags,
)
from invoice_ai.domain.circuit import (
    ApprovalLevels,
    Company,
    ImportRejected,
    PurchaseOrder,
    VendorRow,
    name_key,
    names_conflict,
    order_in_reference,
    same_vendor_name,
    sirens,
)
from invoice_ai.domain.circuit import compact as compact_id
from invoice_ai.domain.document import OcrDocument, OcrWord
from invoice_ai.domain.grounding import FieldEvidence
from invoice_ai.domain.models import Invoice, Issue, RawInvoice
from invoice_ai.domain.rules import RuleContext

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    filename TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN
        ('queued', 'processing', 'approved', 'needs_review', 'failed')),
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    vendor_key TEXT,
    number_key TEXT,
    reviewed_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS documents_status ON documents (status, id);
CREATE INDEX IF NOT EXISTS documents_number ON documents (vendor_key, number_key);

CREATE TABLE IF NOT EXISTS extractions (
    document_id INTEGER PRIMARY KEY REFERENCES documents (id),
    raw_json TEXT NOT NULL,
    invoice_json TEXT NOT NULL,
    issues_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    confidence_json TEXT NOT NULL,
    ocr_kind TEXT NOT NULL,
    ocr_text TEXT NOT NULL,
    ocr_confidence REAL NOT NULL,
    pages_json TEXT NOT NULL,
    timings_json TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents (id),
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    reviewer TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents (id),
    action TEXT NOT NULL,
    detail TEXT,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('reviewer', 'approver')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

Migration = str | Callable[[sqlite3.Connection], None]

MIGRATIONS: tuple[Migration, ...] = (
    SCHEMA,
    """
    ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE documents ADD COLUMN retry_after TEXT;
    ALTER TABLE documents ADD COLUMN uploaded_by TEXT;
    CREATE TABLE approvals (
        id INTEGER PRIMARY KEY,
        document_id INTEGER NOT NULL REFERENCES documents (id),
        username TEXT NOT NULL,
        at TEXT NOT NULL
    );
    CREATE INDEX approvals_document ON approvals (document_id);
    DELETE FROM settings WHERE key = 'session_secret';
    """,
    """
    ALTER TABLE documents ADD COLUMN flags TEXT NOT NULL DEFAULT '';
    """,
    lambda db: _backfill_flags(db),
    lambda db: _create_audit_log(db),
    lambda db: _chain_approvals(db),
    lambda db: _create_exports(db),
    """
    ALTER TABLE documents ADD COLUMN version INTEGER NOT NULL DEFAULT 0;
    """,
    """
    CREATE TABLE IF NOT EXISTS mail_cursors (
        mailbox TEXT PRIMARY KEY,
        uidvalidity INTEGER NOT NULL,
        last_uid INTEGER NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    lambda db: _validation_circuit(db),
)
"""Migration n (à partir de 1) = `MIGRATIONS[n - 1]` : un script SQL, ou une fonction quand il faut
la logique du domaine. On n'en modifie jamais une publiée : on en ajoute une. `PRAGMA user_version`
garde la dernière appliquée."""


APPEND_ONLY = ("audit_log", "events", "corrections")
"""Tables en ajout seul : la base refuse UPDATE et DELETE (déclencheurs de la migration 5)."""


def audit_hash(prev_hash: str, payload: str) -> str:
    """Maillon du journal : empreinte du maillon précédent et du contenu de l'entrée."""
    return hashlib.sha256(f"{prev_hash}\n{payload}".encode()).hexdigest()


def _audit_payload(table: str, row: int | None, document_id: int, data: dict[str, Any]) -> str:
    content = {"table": table, "row": row, "document_id": document_id, **data}
    return json.dumps(content, ensure_ascii=False, sort_keys=True)


def _event_data(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    _, _, action, detail, at = row
    return {"action": action, "detail": detail, "at": at}


def _correction_data(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    _, _, field, old, new, reviewer, at = row
    return {"field": field, "old_value": old, "new_value": new, "reviewer": reviewer, "at": at}


EVENT_COLUMNS = "id, document_id, action, detail, at"
CORRECTION_COLUMNS = "id, document_id, field, old_value, new_value, reviewer, created_at"


def _create_audit_log(db: sqlite3.Connection) -> None:
    """Journal d'audit chaîné (C2). Les événements et corrections déjà présents y entrent, dans
    l'ordre chronologique, pour que la chaîne couvre toute la vie des documents."""
    db.execute(
        "CREATE TABLE audit_log (id INTEGER PRIMARY KEY, payload TEXT NOT NULL,"
        " prev_hash TEXT NOT NULL, hash TEXT NOT NULL UNIQUE)"
    )
    for table in APPEND_ONLY:
        for verb in ("UPDATE", "DELETE"):
            db.execute(
                f"CREATE TRIGGER {table}_no_{verb.lower()} BEFORE {verb} ON {table}"
                f" BEGIN SELECT RAISE(ABORT, '{table} : journal en ajout seul'); END"
            )
    entries = [
        (row[4], "events", row[0], _audit_payload("events", row[0], row[1], _event_data(row)))
        for row in db.execute(f"SELECT {EVENT_COLUMNS} FROM events")
    ] + [
        (
            row[6],
            "corrections",
            row[0],
            _audit_payload("corrections", row[0], row[1], _correction_data(row)),
        )
        for row in db.execute(f"SELECT {CORRECTION_COLUMNS} FROM corrections")
    ]
    prev = ""
    for _, _, _, payload in sorted(entries, key=lambda e: (e[0], e[1], e[2])):
        digest = audit_hash(prev, payload)
        db.execute(
            "INSERT INTO audit_log (payload, prev_hash, hash) VALUES (?, ?, ?)",
            (payload, prev, digest),
        )
        prev = digest


APPROVAL_COLUMNS = "id, document_id, username, at"


def _approval_data(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    _, _, username, at = row
    return {"username": username, "at": at}


EXPECTED_TRIGGERS = frozenset(
    {f"{table}_no_{verb}" for table in APPEND_ONLY for verb in ("update", "delete")}
    | {"approvals_no_update", "exports_no_update", "exports_no_delete"}
)


def _chain_approvals(db: sqlite3.Connection) -> None:
    """Migration 6 : les approbations en cours entrent dans la chaîne, et une approbation ne se
    modifie plus. Elle s'efface encore (une correction les remet à zéro), mais l'effacement est
    journalisé : `audit verify` rejoue le journal et compare le résultat à la table."""
    db.execute(
        "CREATE TRIGGER approvals_no_update BEFORE UPDATE ON approvals"
        " BEGIN SELECT RAISE(ABORT, 'approvals : modification interdite'); END"
    )
    db.create_function("audit_hash", 2, audit_hash, deterministic=True)
    for row in db.execute(f"SELECT {APPROVAL_COLUMNS} FROM approvals ORDER BY id").fetchall():
        Store._audit(db, "approvals", row[0], row[1], _approval_data(row))


def _create_exports(db: sqlite3.Connection) -> None:
    """Migration 7 : journal des exports comptables, en ajout seul (une instruction par appel :
    le corps d'un déclencheur contient un point-virgule)."""
    db.execute(
        "CREATE TABLE exports (id INTEGER PRIMARY KEY,"
        " document_id INTEGER NOT NULL REFERENCES documents (id), number INTEGER NOT NULL,"
        " format TEXT NOT NULL, exported_at TEXT NOT NULL)"
    )
    db.execute("CREATE INDEX exports_document ON exports (document_id)")
    for verb in ("UPDATE", "DELETE"):
        db.execute(
            f"CREATE TRIGGER exports_no_{verb.lower()} BEFORE {verb} ON exports"
            " BEGIN SELECT RAISE(ABORT, 'exports : journal en ajout seul'); END"
        )


DOCUMENT_COLUMNS = [
    "id",
    "filename",
    "path",
    "sha256",
    "status",
    "error",
    "attempts",
    "vendor_key",
    "number_key",
    "reviewed_by",
    "created_at",
    "updated_at",
    "retry_after",
    "uploaded_by",
    "flags",
    "version",
    "rejection_reason",
]


def _validation_circuit(db: sqlite3.Connection) -> None:
    """Migration 10 (A5) : statut `rejected` avec son motif, table des fournisseurs et de leurs
    IBAN importés, bons de commande importés.

    SQLite ne modifie pas une contrainte CHECK : la table `documents` est recréée et recopiée
    (méthode de la documentation de SQLite, clés étrangères inactives pendant la migration),
    puis ses index sont refaits. Les lignes gardent leur numéro : les autres tables les
    désignent toujours."""
    db.execute(
        "CREATE TABLE documents_new (id INTEGER PRIMARY KEY, filename TEXT NOT NULL,"
        " path TEXT NOT NULL, sha256 TEXT NOT NULL UNIQUE, status TEXT NOT NULL CHECK (status IN"
        " ('queued', 'processing', 'approved', 'needs_review', 'failed', 'rejected')),"
        " error TEXT, attempts INTEGER NOT NULL DEFAULT 0, vendor_key TEXT, number_key TEXT,"
        " reviewed_by TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " retry_after TEXT, uploaded_by TEXT, flags TEXT NOT NULL DEFAULT '',"
        " version INTEGER NOT NULL DEFAULT 0, rejection_reason TEXT)"
    )
    present = {row[1] for row in db.execute("PRAGMA table_info(documents)")}
    columns = ", ".join(c for c in DOCUMENT_COLUMNS if c in present)
    db.execute(f"INSERT INTO documents_new ({columns}) SELECT {columns} FROM documents")
    db.execute("DROP TABLE documents")
    db.execute("ALTER TABLE documents_new RENAME TO documents")
    db.execute("CREATE INDEX documents_status ON documents (status, id)")
    db.execute("CREATE INDEX documents_number ON documents (vendor_key, number_key)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS vendors (id INTEGER PRIMARY KEY, name TEXT, name_key TEXT,"
        " siren TEXT UNIQUE, vat_id TEXT UNIQUE, created_by TEXT NOT NULL,"
        " created_at TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS vendor_ibans (id INTEGER PRIMARY KEY,"
        " vendor_id INTEGER NOT NULL REFERENCES vendors (id), iban TEXT NOT NULL,"
        " imported_by TEXT NOT NULL, imported_at TEXT NOT NULL,"
        " after_document INTEGER NOT NULL, UNIQUE (vendor_id, iban))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS purchase_orders (id INTEGER PRIMARY KEY, number TEXT NOT NULL,"
        " number_key TEXT NOT NULL UNIQUE, amount TEXT NOT NULL, imported_by TEXT NOT NULL,"
        " imported_at TEXT NOT NULL)"
    )


@dataclass(frozen=True)
class AuditReport:
    entries: int
    head: str
    """Empreinte du dernier maillon : à noter hors de la machine pour détecter une troncature."""
    problems: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


def _backfill_flags(db: sqlite3.Connection) -> None:
    """Signes de fraude des documents antérieurs à la migration 3, recalculés depuis leurs
    contrôles et leurs corrections : sans eux, une seule approbation suffirait."""
    rows = db.execute(
        "SELECT d.id, e.issues_json FROM documents d JOIN extractions e ON e.document_id = d.id"
    ).fetchall()
    for document_id, issues_json in rows:
        issues = [Issue.model_validate(i) for i in json.loads(issues_json)]
        fields = [
            r[0]
            for r in db.execute(
                "SELECT field FROM corrections WHERE document_id = ?", (document_id,)
            )
        ]
        db.execute(
            "UPDATE documents SET flags = ? WHERE id = ? AND flags = ''",
            (_flags_text(fraud_flags(issues, fields)), document_id),
        )


ROLES = ("reviewer", "approver")
"""`reviewer` corrige et enregistre ; `approver` peut en plus approuver."""

_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT)
    except ValueError:
        return False
    return hmac.compare_digest(candidate.hex(), digest)


MIN_PASSWORD = 12


def _check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"mot de passe trop court ({MIN_PASSWORD} caractères au moins)")


@dataclass(frozen=True)
class User:
    username: str
    role: str
    session_version: int = 0
    active: bool = True

    @property
    def can_approve(self) -> bool:
        return self.role == "approver"


class DocumentLocked(Exception):
    """La facture a été approuvée : plus aucune modification."""


class DocumentChanged(Exception):
    """La facture a été modifiée depuis que le réviseur l'a ouverte (version périmée)."""


def _flags_text(flags: frozenset[str]) -> str:
    return ",".join(sorted(flags))


def _parse_flags(text: str) -> frozenset[str]:
    return frozenset(f for f in text.split(",") if f)


def _approvers(db: sqlite3.Connection, document_id: int) -> set[str]:
    """Approbations encore valables : celles d'un compte désactivé ou qui n'est plus approbateur
    ne comptent plus."""
    rows = db.execute(
        "SELECT DISTINCT a.username FROM approvals a JOIN users u ON u.username = a.username"
        " WHERE a.document_id = ? AND u.active = 1 AND u.role = 'approver'",
        (document_id,),
    )
    return {r["username"] for r in rows}


def _by(detail: str, username: str | None) -> str:
    return f"{detail} (déposé par {username})" if username else detail


def _check_role(role: str) -> None:
    if role not in ROLES:
        raise ValueError(f"rôle inconnu : {role} (attendu : {', '.join(ROLES)})")


def _user(row: sqlite3.Row) -> User:
    return User(row["username"], row["role"], row["session_version"], bool(row["active"]))


MAX_ATTEMPTS = 3
"""Un document qui a fait tomber le processus 3 fois n'est plus remis en file."""


def has_control(text: str) -> bool:
    """Caractère de contrôle (NUL, échappement…) hors saut de ligne et tabulation : interdit
    dans un texte gardé au journal."""
    return any(unicodedata.category(ch) == "Cc" and ch not in "\n\r\t" for ch in text)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _stamp(at: datetime) -> str:
    """Horodatage comparable à `now()` (UTC, à la seconde) ; une heure naïve est locale."""
    return at.astimezone(UTC).isoformat(timespec="seconds")


def match_key(text: str | None) -> str | None:
    """Clé de rapprochement pour les doublons : sans casse, espaces ni ponctuation."""
    if not text:
        return None
    key = "".join(ch for ch in text.casefold() if ch.isalnum())
    return key or None


@dataclass(frozen=True)
class DocumentRow:
    id: int
    filename: str
    path: str
    sha256: str
    status: str
    error: str | None
    attempts: int
    reviewed_by: str | None
    created_at: str
    updated_at: str
    version: int = 0
    """Augmente à chaque révision : deux révisions sur la même version, la seconde est refusée."""
    rejection_reason: str | None = None


LOCKED_STATUSES = frozenset({"approved", "rejected"})
"""Décisions définitives : la facture ne se corrige plus."""

MAX_REASON = 1000
"""Caractères d'un motif de rejet."""
MIN_ORDER_KEY = 4
"""Longueur minimale d'un n° de commande cherché dans une référence plus longue."""


@dataclass(frozen=True)
class Vendor:
    id: int
    name: str | None
    siren: str | None
    vat_id: str | None
    ibans: tuple[dict[str, str], ...]
    """IBAN importés : `iban`, `imported_by`, `imported_at`."""


@dataclass(frozen=True)
class StoredExtraction:
    raw: RawInvoice
    invoice: Invoice
    issues: list[Issue]
    evidence: dict[str, dict[str, Any]]
    confidence: dict[str, float]
    ocr_kind: str
    ocr_text: str
    ocr_confidence: float
    pages: list[dict[str, int]]
    timings: dict[str, float]
    model: str


def _evidence_json(evidence: dict[str, FieldEvidence], document: OcrDocument) -> str:
    page_of: dict[int, int] = {}
    for page in document.pages:
        for ocr_word in page.words:
            page_of[id(ocr_word)] = page.number

    def word(w: OcrWord) -> dict[str, Any]:
        b = w.bbox
        return {
            "text": w.text,
            "confidence": round(w.confidence, 3),
            "page": page_of.get(id(w), 1),
            "bbox": [b.left, b.top, b.width, b.height],
        }

    data = {
        path: {
            "value": ev.value,
            "match": round(ev.match, 3),
            "ocr_confidence": round(ev.ocr_confidence, 3),
            "words": [word(w) for w in ev.words],
        }
        for path, ev in evidence.items()
    }
    return json.dumps(data, ensure_ascii=False)


class Store:
    def __init__(self, path: Path, *, migrate: bool = True) -> None:
        """`migrate=False` ouvre la base telle quelle : la vérification du journal ne doit pas
        réécrire ce qu'elle vérifie."""
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
        if migrate:
            self._migrate()

    def _save_before_migration(self) -> None:
        """Copie de la base avant toute migration d'une base existante (`sauvegardes-migration/`
        à côté de la base) : une migration ratée ou une version boguée se défait en la
        restaurant. Une base neuve (version 0) n'a rien à sauvegarder."""
        with self.connect() as db:
            version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version == 0 or version >= len(MIGRATIONS):
            return
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        self.backup(
            self.path.parent / "sauvegardes-migration" / f"avant-v{version}-{stamp}.sqlite3"
        )

    def _migrate(self) -> None:
        """Applique les migrations manquantes. La version est relue sous verrou d'écriture : deux
        processus qui démarrent ensemble n'appliquent pas deux fois la même migration."""
        self._save_before_migration()
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            for version, script in enumerate(MIGRATIONS, start=1):
                db.execute("BEGIN IMMEDIATE")
                try:
                    if db.execute("PRAGMA user_version").fetchone()[0] < version:
                        if callable(script):
                            script(db)
                        else:
                            for statement in script.split(";"):
                                if statement.strip():
                                    db.execute(statement)
                        db.execute(f"PRAGMA user_version = {version}")
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
        finally:
            db.close()

    @property
    def schema_version(self) -> int:
        with self.connect() as db:
            return int(db.execute("PRAGMA user_version").fetchone()[0])

    def backup(self, target: Path) -> None:
        """Copie cohérente de la base (API de sauvegarde de SQLite), même pendant l'écriture."""
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(self.path, timeout=30)
        copy = sqlite3.connect(target)
        try:
            source.backup(copy)
        finally:
            copy.close()
            source.close()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.create_function("audit_hash", 2, audit_hash, deterministic=True)
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    # --- Comptes ------------------------------------------------------------------------

    def add_user(self, username: str, password: str, role: str) -> User:
        _check_role(role)
        _check_new_password(password)
        with self.connect() as db:
            db.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                (username, hash_password(password), role, now()),
            )
        return User(username, role)

    def authenticate(self, username: str, password: str) -> User | None:
        """Compte actif dont le mot de passe est juste, sinon None."""
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if row is None or not check_password(password, row["password_hash"]):
            return None
        user = _user(row)
        return user if user.active else None

    def user(self, username: str) -> User | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        return _user(row) if row else None

    def users(self) -> list[User]:
        with self.connect() as db:
            return [_user(r) for r in db.execute("SELECT * FROM users ORDER BY username")]

    def user_count(self) -> int:
        with self.connect() as db:
            return int(db.execute("SELECT COUNT(*) FROM users WHERE active = 1").fetchone()[0])

    def set_password(self, username: str, password: str) -> None:
        _check_new_password(password)
        self._update_user(username, "password_hash = ?", hash_password(password))

    def set_role(self, username: str, role: str) -> None:
        _check_role(role)
        self._update_user(username, "role = ?", role)

    def set_active(self, username: str, active: bool) -> None:
        self._update_user(username, "active = ?", int(active))

    def end_sessions(self, username: str) -> None:
        """Invalide toutes les sessions ouvertes du compte (déconnexion)."""
        with self.connect() as db:
            db.execute(
                "UPDATE users SET session_version = session_version + 1 WHERE username = ?",
                (username,),
            )

    def _update_user(self, username: str, assignment: str, value: object) -> None:
        """Toute modification d'un compte invalide ses sessions ouvertes."""
        with self.connect() as db:
            changed = db.execute(
                f"UPDATE users SET {assignment}, session_version = session_version + 1"
                " WHERE username = ?",
                (value, username),
            ).rowcount
        if not changed:
            raise ValueError(f"compte inconnu : {username}")

    # --- Documents et file ---------------------------------------------------------------

    def add_document(
        self,
        source: Path,
        storage_dir: Path,
        filename: str | None = None,
        uploaded_by: str | None = None,
        *,
        requeue_failed: bool = True,
    ) -> tuple[DocumentRow, bool]:
        """Copie le fichier dans `storage_dir` et le met en file. Renvoie (ligne, nouveau ?).

        Le même fichier (même empreinte SHA-256) déposé deux fois n'est pas retraité, sauf s'il
        avait échoué (Ollama indisponible…) : le redéposer le remet en file avec de nouvelles
        tentatives (`requeue_failed=False` : jamais, pour la réception automatique).
        `filename` : nom affiché (celui du dépôt), par défaut le nom du fichier source.
        `uploaded_by` : compte qui a déposé le fichier, gardé dans le document et le journal.
        Le verrou d'écriture est pris avant la recherche : deux arrivées simultanées du même
        fichier font un seul document.
        """
        name = filename or source.name
        content = source.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM documents WHERE sha256 = ?", (digest,)).fetchone()
            if existing and existing["status"] == "failed" and requeue_failed:
                existing = db.execute(
                    "UPDATE documents SET status = 'queued', attempts = 0, error = NULL,"
                    " updated_at = ? WHERE id = ? RETURNING *",
                    (now(), existing["id"]),
                ).fetchone()
                self._event(db, existing["id"], "requeued", _by("fichier redéposé", uploaded_by))
                return _row(existing), True
            if existing:
                return _row(existing), False
            storage_dir.mkdir(parents=True, exist_ok=True)
            stored = storage_dir / f"{digest[:16]}{source.suffix.lower()}"
            stored.write_bytes(content)
            stamp = now()
            cursor = db.execute(
                "INSERT INTO documents (filename, path, sha256, status, uploaded_by, created_at,"
                " updated_at) VALUES (?, ?, ?, 'queued', ?, ?, ?)",
                (name, str(stored), digest, uploaded_by, stamp, stamp),
            )
            document_id = cursor.lastrowid
            assert document_id is not None
            self._event(db, document_id, "queued", _by(name, uploaded_by))
            row = db.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
            return _row(row), True

    def mail_cursor(self, mailbox: str) -> tuple[int, int] | None:
        """(UIDVALIDITY, dernier UID relevé) d'une boîte IMAP, ou None si jamais relevée."""
        with self.connect() as db:
            row = db.execute(
                "SELECT uidvalidity, last_uid FROM mail_cursors WHERE mailbox = ?", (mailbox,)
            ).fetchone()
        return (int(row["uidvalidity"]), int(row["last_uid"])) if row else None

    def set_mail_cursor(self, mailbox: str, uidvalidity: int, last_uid: int) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO mail_cursors (mailbox, uidvalidity, last_uid, updated_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (mailbox) DO UPDATE SET"
                " uidvalidity = excluded.uidvalidity, last_uid = excluded.last_uid,"
                " updated_at = excluded.updated_at",
                (mailbox, uidvalidity, last_uid, now()),
            )

    def claim_next(self, at: datetime | None = None) -> DocumentRow | None:
        """Réclame le plus ancien document en file dont l'heure de reprise est passée (atomique).
        `at` : heure de la réclamation (horloge du travailleur), maintenant par défaut."""
        stamp = _stamp(at) if at is not None else now()
        with self.connect() as db:
            row = db.execute(
                "UPDATE documents SET status = 'processing', attempts = attempts + 1,"
                " updated_at = ? WHERE id = (SELECT id FROM documents WHERE status = 'queued'"
                " AND (retry_after IS NULL OR retry_after <= ?) ORDER BY id LIMIT 1) RETURNING *",
                (stamp, stamp),
            ).fetchone()
            return _row(row) if row else None

    def requeue_stale(self) -> int:
        """Au démarrage : un document resté `processing` (arrêt brutal) repart en file, sauf
        s'il a déjà épuisé ses tentatives (il a sans doute causé l'arrêt) : il passe en échec."""
        with self.connect() as db:
            stamp = now()
            db.execute(
                "UPDATE documents SET status = 'failed', updated_at = ?,"
                " error = 'abandon après ' || attempts || ' tentatives interrompues'"
                " WHERE status = 'processing' AND attempts >= ?",
                (stamp, MAX_ATTEMPTS),
            )
            return db.execute(
                "UPDATE documents SET status = 'queued', updated_at = ? WHERE status = 'processing'",
                (stamp,),
            ).rowcount

    def get(self, document_id: int) -> DocumentRow | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
            return _row(row) if row else None

    def documents(
        self,
        status: str | None = None,
        limit: int = 200,
        *,
        offset: int = 0,
        search: str | None = None,
    ) -> list[DocumentRow]:
        """Documents du plus récent au plus ancien. `search` : fournisseur ou n° de facture,
        comparés sans casse, espaces ni ponctuation (comme pour les doublons)."""
        where, params = self._filter(status, search)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT * FROM documents{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            return [_row(r) for r in rows]

    def count_documents(self, status: str | None = None, *, search: str | None = None) -> int:
        where, params = self._filter(status, search)
        with self.connect() as db:
            return int(db.execute(f"SELECT COUNT(*) FROM documents{where}", params).fetchone()[0])

    @staticmethod
    def _filter(status: str | None, search: str | None) -> tuple[str, tuple[str, ...]]:
        clauses: list[str] = []
        params: list[str] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if search and search.strip():
            key = match_key(search)
            if key is None:
                clauses.append("0")
            else:
                clauses.append("(instr(vendor_key, ?) > 0 OR instr(number_key, ?) > 0)")
                params += [key, key]
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, tuple(params)

    def retry_failed(self, document_id: int, username: str) -> DocumentRow | None:
        """Relance manuelle d'un document en échec : remis en file avec toutes ses tentatives.
        Renvoie `None` si le document n'est pas en échec."""
        with self.connect() as db:
            row = db.execute(
                "UPDATE documents SET status = 'queued', attempts = 0, error = NULL,"
                " retry_after = NULL, updated_at = ? WHERE id = ? AND status = 'failed'"
                " RETURNING *",
                (now(), document_id),
            ).fetchone()
            if row is None:
                return None
            self._event(db, document_id, "requeued", _by("relance manuelle", username))
            return _row(row)

    def counts(self) -> dict[str, int]:
        with self.connect() as db:
            rows = db.execute("SELECT status, COUNT(*) FROM documents GROUP BY status").fetchall()
            return {r[0]: r[1] for r in rows}

    def is_duplicate(self, document_id: int, vendor: str, number: str) -> bool:
        """Une autre facture (non échouée) du même fournisseur porte-t-elle ce numéro ?"""
        with self.connect() as db:
            return _duplicate_of(db, document_id, match_key(vendor), match_key(number)) is not None

    def vendor_ibans(self, document_id: int, invoice: Invoice) -> frozenset[str] | None:
        """IBAN des factures approuvées du même fournisseur : ceux du même nom quand le nom est
        connu, sinon ceux du même n° de TVA (fournisseur renommé). Jamais l'union des deux : une
        facture au nom d'un fournisseur connu ne doit pas emprunter la TVA et l'IBAN d'un autre."""
        vendor_key = match_key(invoice.vendor.name)
        vat_key = match_key(invoice.vendor.vat_id)
        by_name: set[str] = set()
        by_vat: set[str] = set()
        for row in self._approved_invoices(document_id):
            other = Invoice.model_validate_json(row["invoice_json"])
            if not other.vendor.iban:
                continue
            if vendor_key is not None and row["vendor_key"] == vendor_key:
                by_name.add(other.vendor.iban)
            if vat_key is not None and match_key(other.vendor.vat_id) == vat_key:
                by_vat.add(other.vendor.iban)
        own, _, conflict = self._registered_ibans(document_id, invoice)
        return frozenset((by_name or by_vat) | own | conflict) or None

    def _registered_ibans(
        self, document_id: int, invoice: Invoice
    ) -> tuple[set[str], set[str], set[str]]:
        """IBAN importés (O15) : (ceux du fournisseur de la facture, ceux des autres
        fournisseurs, ceux d'un fournisseur au même identifiant mais à un autre nom).

        Le fournisseur se reconnaît à son SIREN ou à son n° de TVA, à condition que le nom de
        la facture soit le sien ; un fournisseur importé sans nom ne se reconnaît que si le nom
        de la facture n'est pas celui d'un autre fournisseur connu. À défaut d'identifiant sur
        la facture, il se reconnaît à son nom. Un même identifiant sous un autre nom est un
        conflit : ses IBAN comptent comme connus (un IBAN nouveau devient `iban_changed`) et
        comme ceux d'un autre (les reprendre donne `iban_of_other_vendor`). Un IBAN importé ne
        vaut que pour les documents reçus après l'import : un import ne blanchit pas l'IBAN
        d'une facture déjà reçue."""
        vendor = invoice.vendor
        ids = sirens(vendor.siren, vendor.siret, vendor.vat_id)
        vat = compact_id(vendor.vat_id)
        own: set[str] = set()
        others: set[str] = set()
        conflict: set[str] = set()
        with self.connect() as db:
            rows = db.execute(
                "SELECT v.id, v.name, v.siren, v.vat_id, i.iban, i.after_document"
                " FROM vendors v LEFT JOIN vendor_ibans i ON i.vendor_id = v.id"
            ).fetchall()
        for row in rows:
            by_id = row["siren"] in ids or bool(vat and row["vat_id"] == vat)
            by_name = same_vendor_name(row["name"], vendor.name)
            if by_id and row["name"] is not None:
                # L'identifiant prouve l'entité : le nom ne la dément que s'il n'a rien de commun
                # (« Martin Informatique » sous le SIREN de « Martin » reste Martin).
                same = not names_conflict(row["name"], vendor.name)
            elif by_id:
                same = not self._name_taken(document_id, invoice, row["id"], rows)
            else:
                same = by_name and not ids and not vat
            if row["iban"] is None:
                continue
            if same:
                if document_id > row["after_document"]:
                    own.add(row["iban"])
            elif by_id:
                conflict.add(row["iban"])
            elif not by_name:
                others.add(row["iban"])
        return own, others, conflict

    def _name_taken(
        self, document_id: int, invoice: Invoice, vendor_id: int, rows: list[sqlite3.Row]
    ) -> bool:
        """Le nom de la facture est-il celui d'un autre fournisseur connu : importé sous un
        autre numéro, ou déjà approuvé sous un autre SIREN ?"""
        name = invoice.vendor.name
        if name is None:
            return False
        if any(r["id"] != vendor_id and same_vendor_name(r["name"], name) for r in rows):
            return True
        ids = sirens(invoice.vendor.siren, invoice.vendor.siret, invoice.vendor.vat_id)
        for row in self._approved_invoices(document_id):
            other = Invoice.model_validate_json(row["invoice_json"]).vendor
            known = sirens(other.siren, other.siret, other.vat_id)
            if same_vendor_name(other.name, name) and known and not known & ids:
                return True
        return False

    def other_vendor_ibans(self, document_id: int, invoice: Invoice) -> frozenset[str]:
        """IBAN des factures approuvées des autres fournisseurs : ni même nom, ni même n° de TVA
        (un fournisseur renommé garde son IBAN sans être pris pour un autre)."""
        vendor_key = match_key(invoice.vendor.name)
        vat_key = match_key(invoice.vendor.vat_id)
        found: set[str] = set()
        for row in self._approved_invoices(document_id):
            other = Invoice.model_validate_json(row["invoice_json"])
            same_name = vendor_key is not None and row["vendor_key"] == vendor_key
            same_vat = vat_key is not None and match_key(other.vendor.vat_id) == vat_key
            if other.vendor.iban and not same_name and not same_vat:
                found.add(other.vendor.iban)
        _, registered, conflict = self._registered_ibans(document_id, invoice)
        return frozenset(found | registered | conflict)

    def similar_invoice(
        self, document_id: int, invoice: Invoice, window_days: int = 20
    ) -> str | None:
        """Autre facture du même fournisseur, même total, à moins de `window_days` jours.

        Moins d'un mois : un loyer ou un abonnement mensuel au même montant n'est pas un doublon.
        """
        vendor_key = match_key(invoice.vendor.name)
        if vendor_key is None or invoice.total is None or invoice.invoice_date is None:
            return None
        with self.connect() as db:
            rows = db.execute(
                "SELECT d.id, e.invoice_json FROM documents d JOIN extractions e"
                " ON e.document_id = d.id WHERE d.id != ? AND d.vendor_key = ?"
                " AND d.status IN ('approved', 'needs_review')"
                " AND COALESCE(d.number_key, '') != COALESCE(?, '')",
                (document_id, vendor_key, match_key(invoice.invoice_number)),
            ).fetchall()
        for row in rows:
            other = Invoice.model_validate_json(row["invoice_json"])
            if other.total != invoice.total or other.invoice_date is None:
                continue
            if abs((other.invoice_date - invoice.invoice_date).days) <= window_days:
                return f"{other.invoice_number} du {other.invoice_date} (document {row['id']})"
        return None

    def _approved_invoices(self, document_id: int) -> list[sqlite3.Row]:
        with self.connect() as db:
            return db.execute(
                "SELECT d.vendor_key, e.invoice_json FROM documents d JOIN extractions e"
                " ON e.document_id = d.id WHERE d.status = 'approved' AND d.id != ?",
                (document_id,),
            ).fetchall()

    def rule_context(
        self,
        document_id: int,
        today: date,
        auto_approve_max: Decimal | None = None,
        *,
        approval_levels: ApprovalLevels = (),
        company: Company | None = None,
    ) -> RuleContext:
        """Contexte des règles pour un document : doublons, IBAN connus, factures proches,
        entreprise destinataire (`company`, sinon celle enregistrée par `invoice-ai company
        set`), bons de commande importés."""
        return RuleContext(
            today=today,
            auto_approve_max=auto_approve_max,
            approval_levels=approval_levels,
            is_duplicate=lambda vendor, number: self.is_duplicate(document_id, vendor, number),
            known_ibans=lambda inv: self.vendor_ibans(document_id, inv),
            similar_invoice=lambda inv: self.similar_invoice(document_id, inv),
            other_vendor_ibans=lambda inv: self.other_vendor_ibans(document_id, inv),
            company=company or self.company(),
            purchase_order=self.purchase_order if self.has_purchase_orders() else None,
        )

    # --- Circuit de validation (A5) ------------------------------------------------------

    def company(self) -> Company | None:
        """Entreprise destinataire enregistrée, ou None."""
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'company'").fetchone()
        if row is None:
            return None
        data = json.loads(row["value"])
        return Company(siren=data.get("siren"), vat_id=data.get("vat_id"), name=data.get("name"))

    def set_company(self, company: Company | None, username: str) -> None:
        """Enregistre (ou efface, avec None) l'entreprise destinataire ; journalisé."""
        stamp = now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if company is None:
                db.execute("DELETE FROM settings WHERE key = 'company'")
                value = None
            else:
                value = {"siren": company.siren, "vat_id": company.vat_id, "name": company.name}
                db.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('company', ?)",
                    (json.dumps(value, ensure_ascii=False),),
                )
            data = {"company": value, "by": username, "at": stamp}
            self._audit(db, "settings", None, 0, data)

    def reject(self, document_id: int, username: str, reason: str) -> DocumentRow:
        """Rejette la facture : décision définitive, motif obligatoire, journalisée. Une facture
        approuvée ou déjà rejetée lève `DocumentLocked` ; une facture pas encore lue (en file,
        en cours) lève `ValueError`."""
        reason = reason.strip()
        if not reason or len(reason) > MAX_REASON or has_control(reason):
            raise ValueError(
                f"motif du rejet requis ({MAX_REASON} caractères au plus, sans caractère de"
                " contrôle)"
            )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM documents WHERE id = ?", (document_id,)).fetchone()
            if row is None:
                raise KeyError(document_id)
            if row["status"] in LOCKED_STATUSES:
                raise DocumentLocked(document_id)
            if row["status"] not in ("needs_review", "failed"):
                raise ValueError("document pas encore traité : attendre la fin de la lecture")
            updated = db.execute(
                "UPDATE documents SET status = 'rejected', rejection_reason = ?,"
                " reviewed_by = ?, updated_at = ?, version = version + 1 WHERE id = ?"
                " RETURNING *",
                (reason, username, now(), document_id),
            ).fetchone()
            self._event(db, document_id, "rejected", f"par {username} : {reason}")
            return _row(updated)

    def import_vendors(self, rows: list[VendorRow], username: str) -> dict[str, int]:
        """Fournisseurs et IBAN connus d'un fichier (O15), tout ou rien. Un fournisseur se
        retrouve par son SIREN ou son n° de TVA ; une ligne qui désigne deux fournisseurs
        différents, ou qui contredit un identifiant déjà connu, refuse le fichier. Les IBAN ne
        valent que pour les documents reçus après l'import ; l'import est journalisé."""
        stamp = now()
        created = added = 0
        errors: list[str] = []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            last_document = db.execute("SELECT COALESCE(MAX(id), 0) FROM documents").fetchone()[0]
            for row in rows:
                found = db.execute(
                    "SELECT * FROM vendors WHERE siren = ? OR vat_id = ?", (row.siren, row.vat_id)
                ).fetchall()
                if len(found) > 1:
                    errors.append(f"ligne {row.line} : SIREN et n° de TVA de deux fournisseurs")
                    continue
                if found:
                    vendor = found[0]
                    clash = [
                        label
                        for label, mine, theirs in (
                            ("SIREN", row.siren, vendor["siren"]),
                            ("n° de TVA", row.vat_id, vendor["vat_id"]),
                        )
                        if mine and theirs and mine != theirs
                    ]
                    if clash:
                        errors.append(f"ligne {row.line} : {', '.join(clash)} différent du fichier")
                        continue
                    vendor_id = vendor["id"]
                    db.execute(
                        "UPDATE vendors SET siren = COALESCE(siren, ?), vat_id = COALESCE(vat_id, ?),"
                        " name = COALESCE(name, ?), name_key = COALESCE(name_key, ?) WHERE id = ?",
                        (row.siren, row.vat_id, row.name, name_key(row.name), vendor_id),
                    )
                else:
                    vendor_id = db.execute(
                        "INSERT INTO vendors (name, name_key, siren, vat_id, created_by,"
                        " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (row.name, name_key(row.name), row.siren, row.vat_id, username, stamp),
                    ).lastrowid
                    created += 1
                if row.iban:
                    added += db.execute(
                        "INSERT OR IGNORE INTO vendor_ibans (vendor_id, iban, imported_by,"
                        " imported_at, after_document) VALUES (?, ?, ?, ?, ?)",
                        (vendor_id, row.iban, username, stamp, last_document),
                    ).rowcount
            if errors:
                raise ImportRejected(errors)
            data = {
                "by": username,
                "at": stamp,
                "rows": len(rows),
                "vendors_created": created,
                "ibans": sorted({r.iban for r in rows if r.iban}),
            }
            self._audit(db, "vendor_import", None, 0, data)
        return {"vendors": created, "ibans": added}

    def vendors(self) -> list[Vendor]:
        with self.connect() as db:
            vendors = db.execute("SELECT * FROM vendors ORDER BY name_key, id").fetchall()
            ibans = db.execute(
                "SELECT vendor_id, iban, imported_by, imported_at FROM vendor_ibans ORDER BY id"
            ).fetchall()
        by_vendor: dict[int, list[dict[str, str]]] = {}
        for i in ibans:
            by_vendor.setdefault(i["vendor_id"], []).append(
                {
                    "iban": i["iban"],
                    "imported_by": i["imported_by"],
                    "imported_at": i["imported_at"],
                }
            )
        return [
            Vendor(v["id"], v["name"], v["siren"], v["vat_id"], tuple(by_vendor.get(v["id"], [])))
            for v in vendors
        ]

    def import_purchase_orders(self, orders: list[PurchaseOrder], username: str) -> int:
        """Bons de commande d'un fichier (O28), tout ou rien ; un numéro déjà connu prend le
        nouveau montant. Journalisé."""
        stamp = now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for order in orders:
                db.execute(
                    "INSERT INTO purchase_orders (number, number_key, amount, imported_by,"
                    " imported_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT (number_key) DO UPDATE"
                    " SET number = excluded.number, amount = excluded.amount,"
                    " imported_by = excluded.imported_by, imported_at = excluded.imported_at",
                    (order.number, match_key(order.number), str(order.amount), username, stamp),
                )
            data = {
                "by": username,
                "at": stamp,
                "orders": [[o.number, str(o.amount)] for o in orders],
            }
            self._audit(db, "purchase_order_import", None, 0, data)
        return len(orders)

    def has_purchase_orders(self) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM purchase_orders LIMIT 1").fetchone() is not None

    def purchase_order(self, number: str) -> PurchaseOrder | None:
        """Bon de commande de ce numéro ; à défaut, le plus long numéro connu (4 caractères au
        moins) écrit tel quel dans la référence, délimité (« PO BC-002 », « BC-002 / lot 2 »,
        mais pas « BC-0025 »)."""
        key = match_key(number)
        if key is None:
            return None
        with self.connect() as db:
            row = db.execute(
                "SELECT number, amount FROM purchase_orders WHERE number_key = ?", (key,)
            ).fetchone()
            candidates = (
                []
                if row is not None
                else db.execute(
                    "SELECT number, amount FROM purchase_orders WHERE length(number_key) >= ?"
                    " AND instr(?, number_key) > 0 ORDER BY length(number_key) DESC",
                    (MIN_ORDER_KEY, key),
                ).fetchall()
            )
        if row is None:
            row = next((c for c in candidates if order_in_reference(c["number"], number)), None)
        return PurchaseOrder(row["number"], Decimal(row["amount"])) if row else None

    # --- Résultats -----------------------------------------------------------------------

    def save_result(
        self,
        document_id: int,
        *,
        status: str,
        raw: RawInvoice,
        invoice: Invoice,
        issues: list[Issue],
        evidence: dict[str, FieldEvidence],
        confidence: dict[str, float],
        document: OcrDocument,
        timings: dict[str, float],
        model: str,
        extra_flags: frozenset[str] = frozenset(),
    ) -> str:
        """Enregistre le résultat et renvoie le statut final. `extra_flags` : marques qui ne
        viennent pas des contrôles (seuil de montant à plusieurs approbateurs).

        Le contrôle des doublons est refait ici, dans une transaction `BEGIN IMMEDIATE` (un seul
        écrivain à la fois) : deux travailleurs qui traitent en même temps deux fichiers portant
        le même numéro ne peuvent pas approuver les deux.
        """
        pages = [{"number": p.number, "width": p.width, "height": p.height} for p in document.pages]
        vendor_key = match_key(invoice.vendor.name)
        number_key = match_key(invoice.invoice_number)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            other = _duplicate_of(db, document_id, vendor_key, number_key)
            if other is not None and not any(i.code == "duplicate" for i in issues):
                issues = [
                    *issues,
                    Issue(
                        code="duplicate",
                        field="invoice_number",
                        severity="error",
                        message=f"facture {invoice.invoice_number} de {invoice.vendor.name} "
                        f"déjà reçue (document {other})",
                    ),
                ]
                confidence = {**confidence, "invoice_number": 0.0}
                status = "needs_review"
            db.execute(
                "INSERT OR REPLACE INTO extractions (document_id, raw_json, invoice_json,"
                " issues_json, evidence_json, confidence_json, ocr_kind, ocr_text,"
                " ocr_confidence, pages_json, timings_json, model, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    document_id,
                    raw.model_dump_json(),
                    invoice.model_dump_json(),
                    json.dumps([i.model_dump() for i in issues], ensure_ascii=False),
                    _evidence_json(evidence, document),
                    json.dumps({k: round(v, 3) for k, v in confidence.items()}),
                    document.kind,
                    document.text,
                    document.mean_confidence,
                    json.dumps(pages),
                    json.dumps({k: round(v, 3) for k, v in timings.items()}),
                    model,
                    now(),
                ),
            )
            db.execute(
                "UPDATE documents SET status = ?, error = NULL, vendor_key = ?, number_key = ?,"
                " flags = ?, updated_at = ? WHERE id = ?",
                (
                    status,
                    vendor_key,
                    number_key,
                    _flags_text(fraud_flags(issues) | extra_flags),
                    now(),
                    document_id,
                ),
            )
            self._event(db, document_id, status, f"{len(issues)} problème(s)")
        return status

    def release(self, document_id: int, error: str, retry_at: datetime) -> None:
        """Le modèle n'a pas servi la requête (O33) : le document repart en file sans perdre la
        tentative que `claim_next` lui avait comptée ; il sera repris à partir de `retry_at`."""
        with self.connect() as db:
            db.execute(
                "UPDATE documents SET status = 'queued', attempts = MAX(attempts - 1, 0),"
                " error = ?, retry_after = ?, updated_at = ? WHERE id = ?",
                (error, _stamp(retry_at), now(), document_id),
            )
            self._event(db, document_id, "retry", error)

    def retry_or_fail(
        self,
        document_id: int,
        error: str,
        delay: timedelta = timedelta(),
        *,
        since: datetime | None = None,
    ) -> str:
        """Échec passager : remet le document en file tant qu'il lui reste des tentatives. Il ne
        sera repris qu'après `delay`, compté depuis `since` (maintenant par défaut) ; les autres
        documents passent entre-temps."""
        retry_at = _stamp((since or datetime.now(UTC)) + delay)
        with self.connect() as db:
            row = db.execute(
                "UPDATE documents SET status = 'queued', error = ?, retry_after = ?, updated_at = ?"
                " WHERE id = ? AND attempts < ? RETURNING id",
                (error, retry_at, now(), document_id, MAX_ATTEMPTS),
            ).fetchone()
            if row is not None:
                self._event(db, document_id, "retry", error)
                return "queued"
        self.mark_failed(document_id, error)
        return "failed"

    def mark_failed(self, document_id: int, error: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE documents SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                (error, now(), document_id),
            )
            self._event(db, document_id, "failed", error)

    def extraction(self, document_id: int) -> StoredExtraction | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM extractions WHERE document_id = ?", (document_id,)
            ).fetchone()
        if row is None:
            return None
        return StoredExtraction(
            raw=RawInvoice.model_validate_json(row["raw_json"]),
            invoice=Invoice.model_validate_json(row["invoice_json"]),
            issues=[Issue.model_validate(i) for i in json.loads(row["issues_json"])],
            evidence=json.loads(row["evidence_json"]),
            confidence=json.loads(row["confidence_json"]),
            ocr_kind=row["ocr_kind"],
            ocr_text=row["ocr_text"],
            ocr_confidence=row["ocr_confidence"],
            pages=json.loads(row["pages_json"]),
            timings=json.loads(row["timings_json"]),
            model=row["model"],
        )

    # --- Révision humaine ----------------------------------------------------------------

    def apply_review(
        self,
        document_id: int,
        *,
        invoice: Invoice,
        corrections: dict[str, tuple[str | None, str | None]],
        issues: list[Issue],
        confidence: dict[str, float],
        reviewer: str,
        approve: bool,
        override_reason: str | None = None,
        expected_version: int | None = None,
        extra_flags: frozenset[str] = frozenset(),
    ) -> str:
        """Enregistre la facture corrigée, ses problèmes recalculés, l'historique champ par
        champ et la décision, et renvoie le statut final. Une approbation malgré des erreurs
        garde sa raison au journal.

        Tout se décide dans une seule transaction `BEGIN IMMEDIATE` : une facture approuvée
        entre-temps par quelqu'un d'autre lève `DocumentLocked`. Toute correction efface les
        approbations déjà données (on approuve ce qu'on a vu). Avec un signe de fraude, présent
        ou passé, il faut deux approbateurs distincts, dont un qui n'a pas corrigé l'identité du
        fournisseur ; sinon l'approbation reste en attente de la seconde.

        `expected_version` : la version que le réviseur a vue ; si quelqu'un a révisé la facture
        depuis, `DocumentChanged` est levée et rien n'est écrit."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT status, flags, version FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
            if current is None or current["status"] in LOCKED_STATUSES:
                raise DocumentLocked(document_id)
            if expected_version is not None and current["version"] != expected_version:
                raise DocumentChanged(document_id)
            stamp = now()
            flags = _parse_flags(current["flags"]) | fraud_flags(issues, corrections) | extra_flags
            if corrections:
                reset = db.execute("DELETE FROM approvals WHERE document_id = ?", (document_id,))
                if reset.rowcount:
                    data = {"reset": reset.rowcount, "by": reviewer, "at": stamp}
                    self._audit(db, "approvals", None, document_id, data)
            for path, (old, new) in corrections.items():
                cursor = db.execute(
                    "INSERT INTO corrections (document_id, field, old_value, new_value, reviewer,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (document_id, path, old, new, reviewer, stamp),
                )
                row = (cursor.lastrowid, document_id, path, old, new, reviewer, stamp)
                self._audit(db, "corrections", cursor.lastrowid, document_id, _correction_data(row))
            db.execute(
                "UPDATE extractions SET invoice_json = ?, issues_json = ?, confidence_json = ?"
                " WHERE document_id = ?",
                (
                    invoice.model_dump_json(),
                    json.dumps([i.model_dump() for i in issues], ensure_ascii=False),
                    json.dumps({k: round(v, 3) for k, v in confidence.items()}),
                    document_id,
                ),
            )
            status = "needs_review"
            action = "corrected"
            detail = f"{len(corrections)} correction(s) par {reviewer}"
            if approve:
                cursor = db.execute(
                    "INSERT INTO approvals (document_id, username, at) VALUES (?, ?, ?)",
                    (document_id, reviewer, stamp),
                )
                approval = (cursor.lastrowid, document_id, reviewer, stamp)
                self._audit(
                    db, "approvals", cursor.lastrowid, document_id, _approval_data(approval)
                )
                approvers = _approvers(db, document_id)
                editors = {
                    r["reviewer"]
                    for r in db.execute(
                        "SELECT DISTINCT reviewer FROM corrections WHERE document_id = ?"
                        f" AND field IN ({', '.join('?' * len(IDENTITY_FIELDS))})",
                        (document_id, *sorted(IDENTITY_FIELDS)),
                    )
                }
                if approval_complete(flags, approvers, editors):
                    status, action = "approved", "approved_by_human"
                else:
                    action = "approval_pending"
                    detail += (
                        f" ; approbation {len(approvers)}/{approvals_needed(flags)}"
                        f" ({', '.join(sorted(flags))}) : une autre personne doit approuver"
                    )
            if approve and override_reason:
                codes = ", ".join(sorted({i.code for i in issues if i.severity == "error"}))
                if status == "approved":
                    action = "approved_with_override"
                detail += f" ; erreurs restantes : {codes} ; raison : {override_reason}"
            db.execute(
                "UPDATE documents SET status = ?, reviewed_by = ?, vendor_key = ?,"
                " number_key = ?, flags = ?, updated_at = ?, version = version + 1"
                " WHERE id = ? AND version = ?",
                (
                    status,
                    reviewer,
                    match_key(invoice.vendor.name),
                    match_key(invoice.invoice_number),
                    _flags_text(flags),
                    stamp,
                    document_id,
                    current["version"],
                ),
            )
            self._event(db, document_id, action, detail)
            return status

    def approvals(self, document_id: int) -> list[str]:
        """Approbateurs en attente sur ce document (effacés à chaque correction)."""
        with self.connect() as db:
            return sorted(_approvers(db, document_id))

    def flags(self, document_id: int) -> frozenset[str]:
        with self.connect() as db:
            row = db.execute("SELECT flags FROM documents WHERE id = ?", (document_id,)).fetchone()
        return _parse_flags(row["flags"]) if row else frozenset()

    def corrections(self, document_id: int) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT field, old_value, new_value, reviewer, created_at FROM corrections"
                " WHERE document_id = ? ORDER BY id",
                (document_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def events(self, document_id: int) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT action, detail, at FROM events WHERE document_id = ? ORDER BY id",
                (document_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    @classmethod
    def _event(
        cls, db: sqlite3.Connection, document_id: int, action: str, detail: str | None
    ) -> None:
        at = now()
        cursor = db.execute(
            "INSERT INTO events (document_id, action, detail, at) VALUES (?, ?, ?, ?)",
            (document_id, action, detail, at),
        )
        data = _event_data((cursor.lastrowid, document_id, action, detail, at))
        cls._audit(db, "events", cursor.lastrowid, document_id, data)

    @staticmethod
    def _audit(
        db: sqlite3.Connection,
        table: str,
        row: int | None,
        document_id: int,
        data: dict[str, Any],
    ) -> None:
        """Ajoute un maillon. La lecture du maillon précédent et l'écriture forment une seule
        instruction : deux écritures concurrentes ne peuvent pas partir du même maillon."""
        payload = _audit_payload(table, row, document_id, data)
        db.execute(
            "INSERT INTO audit_log (payload, prev_hash, hash)"
            " SELECT ?, p, audit_hash(p, ?) FROM"
            " (SELECT COALESCE((SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1), '') AS p)",
            (payload, payload),
        )

    def exportable(self, *, again: bool, fmt: str | None = None) -> list[tuple[int, Invoice]]:
        """Factures approuvées à exporter, par ordre de dépôt. Sans `again`, celles déjà
        exportées sont écartées : dans ce format si `fmt` est donné (un CSV ne retire pas les
        factures du FEC), dans n'importe lequel sinon. Une facture non approuvée n'y figure
        jamais."""
        query = (
            "SELECT d.id, e.invoice_json FROM documents d JOIN extractions e"
            " ON e.document_id = d.id WHERE d.status = 'approved'"
        )
        params: tuple[str, ...] = ()
        if not again and fmt is None:
            query += " AND d.id NOT IN (SELECT document_id FROM exports)"
        elif not again and fmt is not None:
            query += " AND d.id NOT IN (SELECT document_id FROM exports WHERE format = ?)"
            params = (fmt,)
        with self.connect() as db:
            rows = db.execute(query + " ORDER BY d.id", params).fetchall()
        return [(row["id"], Invoice.model_validate_json(row["invoice_json"])) for row in rows]

    def issue_codes(self, document_ids: list[int]) -> dict[int, set[str]]:
        """Codes des contrôles enregistrés de chaque document."""
        if not document_ids:
            return {}
        marks = ",".join("?" * len(document_ids))
        with self.connect() as db:
            rows = db.execute(
                f"SELECT document_id, issues_json FROM extractions WHERE document_id IN ({marks})",
                document_ids,
            ).fetchall()
        return {
            row["document_id"]: {issue["code"] for issue in json.loads(row["issues_json"])}
            for row in rows
        }

    # --- Rétention (RGPD) ------------------------------------------------------------------

    def work_purge_candidates(self, cutoff: str) -> list[int]:
        """Documents traités (approuvés, rejetés ou en échec) dont la dernière modification
        précède `cutoff` et qui gardent encore des données de travail."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT d.id FROM documents d LEFT JOIN extractions e ON e.document_id = d.id"
                " WHERE d.status IN ('approved', 'failed', 'rejected') AND d.updated_at < ?"
                " AND d.path != ''"
                " AND (e.ocr_text != '' OR d.error IS NOT NULL) ORDER BY d.id",
                (cutoff,),
            )
            return [r["id"] for r in rows]

    def legal_purge_candidates(self, cutoff: str) -> list[int]:
        """Documents reçus avant `cutoff` et pas encore effacés."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT id FROM documents WHERE created_at < ? AND path != '' ORDER BY id",
                (cutoff,),
            )
            return [r["id"] for r in rows]

    def is_exported(self, document_id: int) -> bool:
        with self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM exports WHERE document_id = ? LIMIT 1", (document_id,)
            ).fetchone()
            return row is not None

    def wipe_work_data(self, document_id: int) -> None:
        """Efface le texte OCR, la sortie brute du modèle, les boîtes des mots, les pages et le
        message d'erreur ; garde la facture structurée, ses problèmes et ses corrections."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE extractions SET raw_json = '{}', evidence_json = '{}', ocr_text = '',"
                " pages_json = '[]' WHERE document_id = ?",
                (document_id,),
            )
            db.execute("UPDATE documents SET error = NULL WHERE id = ?", (document_id,))
            self._event(db, document_id, "work_data_purged", "données de travail effacées")

    def erase(self, document_id: int, detail: str) -> str:
        """Efface l'extraction et ce qui identifie le document ; renvoie le chemin du fichier, à
        supprimer par l'appelant. L'empreinte est libérée : le même fichier peut être redéposé.
        Restent la ligne du document (numéro, dates, statut) et le journal chaîné."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT path FROM documents WHERE id = ?", (document_id,)).fetchone()
            if row is None:
                raise KeyError(document_id)
            db.execute("DELETE FROM extractions WHERE document_id = ?", (document_id,))
            db.execute(
                "UPDATE documents SET filename = '(effacé)', path = '', sha256 = ?, error = NULL,"
                " vendor_key = NULL, number_key = NULL, updated_at = ? WHERE id = ?",
                (f"effacé-{document_id}", now(), document_id),
            )
            self._event(db, document_id, "erased", detail)
            return str(row["path"])

    def record_export(self, document_ids: list[int], fmt: str) -> int:
        """Réserve un numéro d'écriture par facture, à la suite des exports précédents, et
        journalise l'export. Renvoie le premier numéro. Refuse une facture qui n'est plus
        approuvée (statut relu sous verrou d'écriture)."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Numérotation continue par format : un CSV ne prend pas de numéro au FEC (A47 A-1).
            first = db.execute(
                "SELECT COALESCE(MAX(number), 0) + 1 FROM exports WHERE format = ?", (fmt,)
            ).fetchone()[0]
            stamp = now()
            for offset, document_id in enumerate(document_ids):
                status = db.execute(
                    "SELECT status FROM documents WHERE id = ?", (document_id,)
                ).fetchone()
                if status is None or status["status"] != "approved":
                    raise DocumentLocked(document_id)
                db.execute(
                    "INSERT INTO exports (document_id, number, format, exported_at)"
                    " VALUES (?, ?, ?, ?)",
                    (document_id, first + offset, fmt, stamp),
                )
                self._event(db, document_id, "exported", f"{fmt}, écriture {first + offset}")
            return int(first)

    def step_durations(self) -> dict[str, float]:
        """Durée moyenne (secondes) de chaque étape mesurée (`timings` des extractions)."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT t.key, AVG(t.value) FROM extractions, json_each(extractions.timings_json)"
                " AS t GROUP BY t.key"
            ).fetchall()
        return {str(key): float(average) for key, average in rows}

    def verify_audit_log(self) -> AuditReport:
        """Recalcule la chaîne et la confronte aux tables `events`, `corrections` et
        `approvals` ; contrôle la version du schéma et la présence des déclencheurs."""
        problems: list[str] = []
        logged: dict[tuple[str, int], str] = {}
        approvals: dict[int, str] = {}
        with self.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version != len(MIGRATIONS):
                problems.append(
                    f"schéma en version {version} au lieu de {len(MIGRATIONS)} : base rétrogradée"
                    " ou non migrée, journal non vérifiable"
                )
                return AuditReport(entries=0, head="", problems=tuple(problems))
            triggers = {
                r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
            }
            problems += [
                f"déclencheur {name} absent" for name in sorted(EXPECTED_TRIGGERS - triggers)
            ]
            rows = db.execute("SELECT id, payload, prev_hash, hash FROM audit_log ORDER BY id")
            expected_prev = ""
            for entry in rows.fetchall():
                if entry["hash"] != audit_hash(entry["prev_hash"], entry["payload"]):
                    problems.append(f"entrée {entry['id']} modifiée")
                if entry["prev_hash"] != expected_prev:
                    problems.append(
                        f"chaîne rompue à l'entrée {entry['id']} : entrée supprimée ou insérée"
                    )
                expected_prev = entry["hash"]
                try:
                    content = json.loads(entry["payload"])
                    table = content["table"]
                except (ValueError, TypeError, KeyError):
                    problems.append(f"entrée {entry['id']} illisible")
                    continue
                if table in ("events", "corrections"):
                    logged[(table, content["row"])] = entry["payload"]
                elif table == "approvals" and content.get("row") is not None:
                    approvals[content["row"]] = entry["payload"]
                elif table == "approvals" and "reset" in content:
                    for row_id, payload in list(approvals.items()):
                        if json.loads(payload)["document_id"] == content["document_id"]:
                            del approvals[row_id]
            head = expected_prev
            for row in db.execute(f"SELECT {APPROVAL_COLUMNS} FROM approvals").fetchall():
                expected = _audit_payload("approvals", row[0], row[1], _approval_data(row))
                if approvals.pop(row[0], None) != expected:
                    problems.append(f"approvals {row[0]} absente du journal : approbation forgée")
            problems += [f"approvals {row} effacée hors journal" for row in approvals]
            for table, columns, to_data in (
                ("events", EVENT_COLUMNS, _event_data),
                ("corrections", CORRECTION_COLUMNS, _correction_data),
            ):
                for row in db.execute(f"SELECT {columns} FROM {table}").fetchall():
                    expected = _audit_payload(table, row[0], row[1], to_data(row))
                    if logged.pop((table, row[0]), None) != expected:
                        problems.append(f"{table} {row[0]} ne correspond plus au journal")
            problems += [f"{table} {row} ne correspond plus au journal : ligne supprimée"
                         for table, row in logged]  # fmt: skip
            entries = db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        return AuditReport(entries=entries, head=head, problems=tuple(problems))


def _duplicate_of(
    db: sqlite3.Connection, document_id: int, vendor_key: str | None, number_key: str | None
) -> int | None:
    if vendor_key is None or number_key is None:
        return None
    row = db.execute(
        "SELECT id FROM documents WHERE vendor_key = ? AND number_key = ? AND id != ?"
        " AND status IN ('approved', 'needs_review') ORDER BY id LIMIT 1",
        (vendor_key, number_key, document_id),
    ).fetchone()
    return int(row[0]) if row else None


def _row(row: sqlite3.Row) -> DocumentRow:
    return DocumentRow(
        id=row["id"],
        filename=row["filename"],
        path=row["path"],
        sha256=row["sha256"],
        status=row["status"],
        error=row["error"],
        attempts=row["attempts"],
        reviewed_by=row["reviewed_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        version=row["version"],
        rejection_reason=row["rejection_reason"],
    )
