"""API HTTP et pages web de révision humaine.

- Pages : connexion (`/login`), tableau de bord (`/`), file à revoir (`/review`), détail d'une
  facture (`/documents/{id}`) avec l'image, les champs signalés et le formulaire de correction.
- JSON : `/api/documents` (liste, dépôt), `/api/documents/{id}` (détail),
  `/api/documents/{id}/review` (correction et approbation).

Toutes les routes exigent une session. Le réviseur est l'utilisateur connecté ; seul un
`approver` approuve, une facture approuvée est verrouillée, et un IBAN modifié à la main doit être
approuvé par une autre personne que celle qui l'a saisi.
"""

from __future__ import annotations

import hmac
import logging
import sqlite3
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, StrictStr
from starlette.middleware.trustedhost import TrustedHostMiddleware

from invoice_ai.alerts import AlertMonitor
from invoice_ai.api.auth import (
    SAFE_METHODS,
    SESSION_COOKIE,
    SESSION_LIFETIME,
    LoginThrottle,
    Session,
    load_secret,
    read_session,
    safe_next,
    same_origin,
    sign_session,
)
from invoice_ai.domain.approval import approvals_needed, level_flags
from invoice_ai.domain.circuit import (
    ImportRejected,
    parse_order_file,
    parse_vendor_file,
    required_approvals,
)
from invoice_ai.domain.models import CORE_FIELDS, Invoice, Issue
from invoice_ai.domain.rules import RULE_CODES, validate
from invoice_ai.reception import MAX_BYTES, SIGNATURES, Poller
from invoice_ai.retention import RetentionPolicy, RetentionWorker
from invoice_ai.storage.db import (
    LOCKED_STATUSES,
    MAX_REASON,
    DocumentChanged,
    DocumentLocked,
    DocumentRow,
    Store,
    User,
    has_control,
)
from invoice_ai.worker import Worker, local_today, page_image_path

log = logging.getLogger(__name__)
TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
MAX_UPLOAD_BYTES = MAX_BYTES
MAX_IMPORT_BYTES = 2 * 1024 * 1024
"""Fichier de fournisseurs ou de commandes : au-delà, ce n'est pas un export de PME."""
PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

EDITABLE_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("invoice_number", "N° de facture", "text"),
    ("invoice_date", "Date", "date"),
    ("due_date", "Échéance", "date"),
    ("currency", "Devise (ISO)", "text"),
    ("vendor.name", "Fournisseur", "text"),
    ("vendor.vat_id", "N° TVA fournisseur", "text"),
    ("vendor.iban", "IBAN", "text"),
    ("vendor.address", "Adresse fournisseur", "text"),
    ("customer.name", "Client", "text"),
    ("customer.vat_id", "N° TVA client", "text"),
    ("customer.siren", "SIREN client", "text"),
    ("purchase_order", "Bon de commande", "text"),
    ("subtotal", "Total HT", "amount"),
    ("tax_rate", "Taux de TVA (%)", "amount"),
    ("tax_amount", "TVA", "amount"),
    ("total", "Total TTC", "amount"),
)


@dataclass
class AppConfig:
    store: Store
    files_dir: Path
    worker: Worker
    background_workers: int = 1
    today: Callable[[], date] = local_today
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1")
    secure_cookies: bool = False
    session_key: Path | None = None
    """Fichier de la clé de session ; par défaut `session.key` à côté de la base."""
    model_available: Callable[[], bool] | None = None
    model_status: Callable[[], str] | None = None
    """Raison lisible quand le modèle ne sert pas (« modèle absent : ollama pull … »)."""
    """Sonde du modèle pour `/health` (Ollama joignable et modèle présent)."""
    health_ttl: float = 5.0
    """Secondes pendant lesquelles `/health` rend sa dernière réponse : une rafale de sondes ne
    relance pas la base et le modèle à chaque fois (O36)."""
    clock: Callable[[], float] = time.monotonic
    alert_webhook: str | None = None
    retention: RetentionPolicy | None = None
    """Purge des données de travail et des pièces échues, une fois par jour (O18)."""
    """URL du webhook d'alerte (file longue, modèle indisponible) ; aucun contrôle sans elle."""
    shutdown_timeout: float = 120.0
    """Secondes laissées au document en cours à l'arrêt du service."""
    metrics_token: str | None = None
    """Jeton porteur de `/metrics` ; sans jeton, la route reste fermée (403)."""
    data_notice: str | None = None
    """Bandeau sur chaque page quand les factures sortent du réseau du client (Mistral)."""
    receivers: tuple[Poller, ...] = ()
    """Réception automatique (dossier surveillé, boîte IMAP) : un fil de fond chacune."""


class NotAuthenticated(Exception):
    pass


def current_user(request: Request) -> User:
    store: Store = request.app.state.store
    token = request.cookies.get(SESSION_COOKIE)
    session = read_session(request.app.state.secret, token, datetime.now(UTC)) if token else None
    user = store.user(session.username) if session else None
    if user is None or session is None or not user.active:
        raise NotAuthenticated
    if user.session_version != session.version:
        raise NotAuthenticated
    return user


CurrentUser = Annotated[User, Depends(current_user)]
PageNumber = Annotated[int, Query(ge=1, le=1_000_000)]
PageSize = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]


class FieldError(ValueError):
    pass


LINE_FIELDS: dict[str, str] = {
    "description": "text",
    "quantity": "amount",
    "unit_price": "amount",
    "amount": "amount",
}
"""Colonnes d'une ligne de facture modifiables : `line_items.<n>.<colonne>`, n à partir de 0."""
UPPER_FIELDS = frozenset({"currency", "vendor.vat_id", "vendor.iban", "customer.vat_id"})
PARIS = ZoneInfo("Europe/Paris")


def paris_time(stamp: str | None) -> str:
    """Horodatage ISO enregistré en UTC, affiché à l'heure de Paris (`31/12/2026 23:30`)."""
    if not stamp:
        return ""
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(PARIS).strftime("%d/%m/%Y %H:%M")


TEMPLATES.env.filters["paris"] = paris_time


def line_path(path: str) -> tuple[int, str] | None:
    """`line_items.2.amount` → (2, "amount") ; `None` si ce n'est pas un champ de ligne."""
    head, _, rest = path.partition(".")
    index, _, attr = rest.partition(".")
    if head != "line_items" or not (index.isascii() and index.isdigit() and len(index) < 6):
        return None
    if attr not in LINE_FIELDS:
        return None
    return int(index), attr


def field_kind(invoice: Invoice, path: str) -> str:
    kinds = {p: kind for p, _, kind in EDITABLE_FIELDS}
    if path in kinds:
        return kinds[path]
    line = line_path(path)
    if line is None or line[0] >= len(invoice.line_items):
        raise FieldError(f"champ non modifiable : {path}")
    return LINE_FIELDS[line[1]]


def get_field(invoice: Invoice, path: str) -> Any:
    line = line_path(path)
    if line is not None:
        return getattr(invoice.line_items[line[0]], line[1])
    head, _, tail = path.partition(".")
    value = getattr(invoice, head)
    return getattr(value, tail) if tail else value


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


class RejectIn(BaseModel):
    reason: StrictStr = Field(max_length=MAX_REASON)
    """Motif du rejet, obligatoire, gardé au journal."""


class ReviewIn(BaseModel):
    values: dict[str, str]
    approve: bool = True
    override_reason: str | None = None
    version: int | None = None
    """Version vue à l'ouverture (`GET /api/documents/{id}`) : 409 si la facture a changé depuis."""


Change = tuple[str | None, str | None]


MAX_DIGITS = 12
"""Chiffres avant la virgule d'un montant saisi : au-delà, ce n'est pas une facture."""


def apply_values(invoice: Invoice, values: dict[str, str]) -> tuple[Invoice, dict[str, Change]]:
    """Applique les valeurs saisies (format normalisé : dates ISO, montants `1234.56`).

    Renvoie la facture corrigée et le dictionnaire des champs réellement modifiés (ancien, nouveau).
    """
    data = invoice.model_dump()
    changes: dict[str, Change] = {}
    for path, text in values.items():
        kind = field_kind(invoice, path)
        text = text.strip()
        new: Any
        line = line_path(path)
        if not text and line is not None and kind == "amount":
            raise FieldError(f"{path} : une ligne ne se vide pas, corriger sa valeur")
        if not text:
            new = None
        elif kind == "date":
            try:
                new = date.fromisoformat(text)
            except ValueError as exc:
                raise FieldError(f"{path} : date attendue AAAA-MM-JJ, reçu « {text} »") from exc
        elif kind == "amount":
            try:
                new = Decimal(text.replace(",", "."))
            except InvalidOperation as exc:
                raise FieldError(f"{path} : montant attendu (1234.56), reçu « {text} »") from exc
            if not new.is_finite() or new.adjusted() > MAX_DIGITS:
                raise FieldError(f"{path} : montant attendu (1234.56), reçu « {text} »")
        else:
            new = text.upper() if path in UPPER_FIELDS else text
        old = get_field(invoice, path)
        if as_text(old) != as_text(new):
            changes[path] = (as_text(old) or None, as_text(new) or None)
            head, _, tail = path.partition(".")
            if line is not None:
                data["line_items"][line[0]][line[1]] = new
            elif tail:
                data[head][tail] = new
            else:
                data[head] = new
    return Invoice.model_validate(data), changes


def create_app(config: AppConfig) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        requeued = config.store.requeue_stale()
        if requeued:
            log.info("%s document(s) interrompu(s) remis en file", requeued)
        # Copie de tous les réglages (plafond d'approbation automatique compris) ; seul le signal
        # d'arrêt est propre à chaque travailleur.
        workers = [
            replace(config.worker, stop=threading.Event()) for _ in range(config.background_workers)
        ]
        threads = [worker.start() for worker in workers]
        monitor = None
        if config.alert_webhook:
            monitor = AlertMonitor(
                store=config.store, url=config.alert_webhook, model_available=config.model_available
            )
            monitor.start()
        retention = None
        if config.retention is not None:
            retention = RetentionWorker(config.store, config.files_dir, config.retention)
            retention.start()
        receiving = [receiver.start() for receiver in config.receivers]
        yield
        for receiver in config.receivers:
            receiver.stop.set()
        for thread in receiving:
            thread.join(timeout=config.shutdown_timeout)
        if monitor is not None:
            monitor.stop.set()
        if retention is not None:
            retention.stop.set()
        # Arrêt progressif : plus de nouveau document, celui en cours se termine.
        for worker in workers:
            worker.stop.set()
        for thread in threads:
            thread.join(timeout=config.shutdown_timeout)
            if thread.is_alive():
                log.warning("arrêt : un document est encore en cours, il sera repris au démarrage")

    app = FastAPI(
        title="invoice-ai", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    store = config.store
    secret = load_secret(config.session_key or store.path.parent / "session.key")
    throttle = LoginThrottle()

    @app.middleware("http")
    async def check_origin(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        headers = request.headers
        if request.method not in SAFE_METHODS and not same_origin(
            headers.get("host"), headers.get("origin"), headers.get("referer")
        ):
            return JSONResponse({"detail": "requête d'une autre origine refusée"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(config.allowed_hosts))

    @app.exception_handler(NotAuthenticated)
    async def not_authenticated(request: Request, _: NotAuthenticated) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "connexion requise"}, status_code=401)
        query = urlencode({"next": request.url.path})
        return RedirectResponse(f"/login?{query}", status_code=303)

    app.state.store = store
    app.state.secret = secret
    app.state.data_notice = config.data_notice

    def document_or_404(document_id: int) -> DocumentRow:
        row = store.get(document_id)
        if row is None:
            raise HTTPException(404, "document inconnu")
        return row

    def save_upload(upload: UploadFile, user: User) -> tuple[DocumentRow, bool]:
        name = Path(upload.filename or "").name
        suffix = Path(name).suffix.lower()
        if suffix not in SIGNATURES:
            raise HTTPException(415, f"format non pris en charge : {suffix or '?'}")
        head = upload.file.read(8)
        if not head.startswith(SIGNATURES[suffix]):
            raise HTTPException(
                415, f"{name} : le contenu ne correspond pas à l'extension {suffix}"
            )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"upload{suffix}"
            size = len(head)
            with path.open("wb") as out:
                out.write(head)
                while chunk := upload.file.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, f"{name} : fichier trop gros (max 25 Mo)")
                    out.write(chunk)
            return store.add_document(
                path, config.files_dir, filename=name, uploaded_by=user.username
            )

    def detail(row: DocumentRow) -> dict[str, Any]:
        stored = store.extraction(row.id)
        out: dict[str, Any] = {
            "id": row.id,
            "filename": row.filename,
            "status": row.status,
            "error": row.error,
            "reviewed_by": row.reviewed_by,
            "version": row.version,
            "rejection_reason": row.rejection_reason,
            "approvals": store.approvals(row.id),
            "approvals_needed": approvals_needed(store.flags(row.id)),
            "flags": sorted(store.flags(row.id)),
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
        if stored is not None:
            out |= {
                "invoice": stored.invoice.model_dump(mode="json"),
                "raw": stored.raw.model_dump(mode="json"),
                "issues": [i.model_dump() for i in stored.issues],
                "confidence": stored.confidence,
                "evidence": stored.evidence,
                "ocr_kind": stored.ocr_kind,
                "ocr_confidence": stored.ocr_confidence,
                "pages": stored.pages,
                "timings": stored.timings,
                "model": stored.model,
                "corrections": store.corrections(row.id),
            }
        out["events"] = store.events(row.id)
        return out

    def retry(document_id: int, user: User) -> DocumentRow:
        document_or_404(document_id)
        row = store.retry_failed(document_id, user.username)
        if row is None:
            raise HTTPException(409, "seul un document en échec peut être relancé")
        return row

    def rule_issues(invoice: Invoice, document_id: int) -> list[Issue]:
        worker = config.worker
        context = store.rule_context(
            document_id,
            config.today(),
            worker.auto_approve_max,
            approval_levels=worker.approval_levels,
            company=worker.company,
        )
        return validate(invoice, context)

    def reject(document_id: int, user: User, reason: str) -> DocumentRow:
        document_or_404(document_id)
        if not user.can_approve:
            raise HTTPException(403, "seul un approbateur peut rejeter une facture")
        if not reason.strip():
            raise HTTPException(422, "motif du rejet requis")
        if has_control(reason):
            raise HTTPException(422, "motif du rejet : caractère de contrôle interdit")
        try:
            return store.reject(document_id, user.username, reason)
        except DocumentLocked as exc:
            raise HTTPException(409, "facture déjà approuvée ou rejetée : verrouillée") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    def read_import(upload: UploadFile, user: User) -> bytes:
        if not user.can_approve:
            raise HTTPException(403, "seul un approbateur importe un fichier de référence")
        content = upload.file.read(MAX_IMPORT_BYTES + 1)
        if len(content) > MAX_IMPORT_BYTES:
            raise HTTPException(413, "fichier trop gros (2 Mo au plus)")
        return content

    def review(
        document_id: int,
        values: dict[str, str],
        user: User,
        approve: bool,
        override_reason: str | None = None,
        version: int | None = None,
    ) -> str:
        """Applique les corrections, revalide la facture et enregistre la décision.

        Les règles sont rejouées sur la facture corrigée. Les signaux qui ne viennent pas des
        règles (ancrage, OCR, étiquettes) restent sur les champs non modifiés. L'ancrage repart
        de la lecture : 1 pour un champ saisi par un humain, 0 pour un champ encore en erreur.
        Approuver alors qu'une erreur subsiste exige une raison, gardée au journal. Renvoie le
        statut : une approbation qui attend une seconde personne laisse `needs_review`.
        """
        row = document_or_404(document_id)
        stored = store.extraction(row.id)
        if stored is None:
            raise HTTPException(409, "pas encore d'extraction pour ce document")
        if row.status in LOCKED_STATUSES:
            raise HTTPException(409, "facture approuvée ou rejetée : elle est verrouillée")
        if approve and not user.can_approve:
            raise HTTPException(403, "seul un approbateur peut approuver une facture")
        try:
            invoice, changes = apply_values(stored.invoice, values)
        except FieldError as exc:
            raise HTTPException(422, str(exc)) from exc
        kept = [
            i
            for i in stored.issues
            if i.code not in RULE_CODES and (i.field is None or i.field not in changes)
        ]
        issues = rule_issues(invoice, row.id) + kept
        errors = [i for i in issues if i.severity == "error"]
        reason = (override_reason or "").strip() or None
        if approve and errors and reason is None:
            codes = ", ".join(sorted({i.code for i in errors}))
            raise HTTPException(
                422,
                f"erreurs restantes ({codes}) : corrigez-les ou donnez une raison pour passer outre",
            )
        human = set(changes) | {c["field"] for c in store.corrections(row.id)}
        confidence = {
            path: ev["match"] * ev["ocr_confidence"] for path, ev in stored.evidence.items()
        }
        confidence |= dict.fromkeys(human, 1.0)
        confidence |= {i.field: 0.0 for i in errors if i.field is not None}
        try:
            return store.apply_review(
                row.id,
                invoice=invoice,
                corrections=changes,
                issues=issues,
                confidence=confidence,
                reviewer=user.username,
                approve=approve,
                override_reason=reason if approve and errors else None,
                expected_version=version,
                extra_flags=level_flags(
                    required_approvals(invoice.total, config.worker.approval_levels)
                ),
            )
        except DocumentLocked as exc:
            raise HTTPException(409, "facture approuvée ou rejetée : elle est verrouillée") from exc
        except DocumentChanged as exc:
            raise HTTPException(
                409, "facture modifiée entre-temps par quelqu'un d'autre : rechargez-la"
            ) from exc

    # --- Connexion -----------------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/") -> HTMLResponse:
        return login_form(request, next, error=None, status_code=200)

    def login_form(
        request: Request, next: str, error: str | None, status_code: int
    ) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "login.html",
            {"next": safe_next(next), "error": error, "no_users": store.user_count() == 0},
            status_code=status_code,
        )

    @app.post("/login", response_model=None)
    def login(
        request: Request,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
        next: Annotated[str, Form()] = "/",
    ) -> Response:
        name = username.strip()
        stamp = datetime.now(UTC)
        ip = request.client.host if request.client else None
        if not throttle.attempt(name, stamp, ip):
            log.warning("connexion bloquée après trop d'échecs : %r", name[:64])
            message = "trop d'échecs : réessayez dans 15 minutes"
            return login_form(request, next, message, status_code=429)
        user = store.authenticate(name, password)
        if user is None:
            log.warning("échec de connexion pour %r", name[:64])
            throttle.failed(stamp)
            return login_form(request, next, "identifiants incorrects", status_code=401)
        throttle.succeeded(name, ip)
        log.info("connexion de %s", user.username)
        response = RedirectResponse(safe_next(next), status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            sign_session(secret, Session(user.username, user.session_version), stamp),
            max_age=int(SESSION_LIFETIME.total_seconds()),
            httponly=True,
            samesite="strict",
            secure=config.secure_cookies,
        )
        return response

    @app.post("/logout")
    def logout(request: Request) -> RedirectResponse:
        """Ferme toutes les sessions du compte : un jeton copié ne sert plus."""
        store.end_sessions(current_user(request).username)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE)
        return response

    # --- API JSON ------------------------------------------------------------------------

    @app.get("/api/documents")
    def api_list(
        _: CurrentUser,
        response: Response,
        status: str | None = None,
        q: str | None = None,
        page: PageNumber = 1,
        size: PageSize = PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """Liste paginée ; le nombre total de documents trouvés est dans `X-Total-Count`."""
        response.headers["X-Total-Count"] = str(store.count_documents(status, search=q))
        rows = store.documents(status, size, offset=(page - 1) * size, search=q)
        return [
            {"id": r.id, "filename": r.filename, "status": r.status, "updated_at": r.updated_at}
            for r in rows
        ]

    @app.post("/api/documents", status_code=201)
    def api_upload(
        user: CurrentUser, files: Annotated[list[UploadFile], File()]
    ) -> list[dict[str, Any]]:
        out = []
        for upload in files:
            row, created = save_upload(upload, user)
            out.append(
                {"id": row.id, "filename": row.filename, "status": row.status, "new": created}
            )
        return out

    @app.get("/api/documents/{document_id}")
    def api_detail(_: CurrentUser, document_id: int) -> dict[str, Any]:
        return detail(document_or_404(document_id))

    @app.post("/api/documents/{document_id}/retry")
    def api_retry(user: CurrentUser, document_id: int) -> dict[str, Any]:
        return detail(retry(document_id, user))

    @app.post("/api/documents/{document_id}/review")
    def api_review(user: CurrentUser, document_id: int, body: ReviewIn) -> dict[str, Any]:
        review(document_id, body.values, user, body.approve, body.override_reason, body.version)
        return detail(document_or_404(document_id))

    @app.post("/api/documents/{document_id}/reject")
    def api_reject(user: CurrentUser, document_id: int, body: RejectIn) -> dict[str, Any]:
        return detail(reject(document_id, user, body.reason))

    @app.get("/api/vendors")
    def api_vendors(_: CurrentUser) -> list[dict[str, Any]]:
        return [
            {
                "id": v.id,
                "name": v.name,
                "siren": v.siren,
                "vat_id": v.vat_id,
                "ibans": list(v.ibans),
            }
            for v in store.vendors()
        ]

    @app.post("/api/vendors/import")
    def api_import_vendors(
        user: CurrentUser, file: Annotated[UploadFile, File()]
    ) -> dict[str, int]:
        """CSV `nom;siren;tva;iban` : tout ou rien, chaque ligne fausse est nommée."""
        try:
            rows = parse_vendor_file(read_import(file, user))
            return store.import_vendors(rows, user.username)
        except ImportRejected as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/purchase-orders/import")
    def api_import_orders(user: CurrentUser, file: Annotated[UploadFile, File()]) -> dict[str, int]:
        """CSV `numero;montant_ttc` : tout ou rien, chaque ligne fausse est nommée."""
        try:
            orders = parse_order_file(read_import(file, user))
        except ImportRejected as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"orders": store.import_purchase_orders(orders, user.username)}

    @app.get("/api/stats")
    def api_stats(_: CurrentUser) -> dict[str, int]:
        return store.counts()

    health_cache: dict[str, Any] = {}

    @app.get("/health")
    def health() -> JSONResponse:
        """Pour la supervision, sans session : état de la base et du modèle, longueur de la
        file. Aucune donnée de facture. Réponse gardée `health_ttl` secondes."""
        now = config.clock()
        if health_cache and now - health_cache["at"] < config.health_ttl:
            return JSONResponse(health_cache["body"], status_code=health_cache["status"])
        try:
            counts = store.counts()
            database = "ok"
        except sqlite3.Error:
            counts, database = {}, "indisponible"
        model = config.model_available() if config.model_available else None
        healthy = database == "ok" and model is not False
        body = {
            "status": "ok" if healthy else "dégradé",
            "database": database,
            "model_available": model,
            "queued": counts.get("queued", 0),
            "failed": counts.get("failed", 0),
        }
        if model is False and config.model_status is not None:
            body["detail"] = config.model_status()
        status = 200 if healthy else 503
        health_cache.update(at=now, body=body, status=status)
        return JSONResponse(body, status_code=status)

    @app.get("/metrics")
    def metrics(request: Request) -> Response:
        """Format texte Prometheus : documents par statut, durée moyenne par étape. Sans
        session, mais avec le jeton porteur configuré ; aucune donnée de facture."""
        if not config.metrics_token:
            return Response("métriques désactivées : aucun jeton configuré", status_code=403)
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(given.encode(), config.metrics_token.encode()):
            return Response("jeton requis", status_code=401, headers={"WWW-Authenticate": "Bearer"})
        counts = store.counts()
        lines = ["# TYPE invoice_ai_documents gauge"]
        for status in ("queued", "processing", "needs_review", "approved", "failed", "rejected"):
            lines.append(f'invoice_ai_documents{{status="{status}"}} {counts.get(status, 0)}')
        lines.append("# TYPE invoice_ai_step_seconds_avg gauge")
        for step, average in sorted(store.step_durations().items()):
            lines.append(f'invoice_ai_step_seconds_avg{{step="{step}"}} {average:.3f}')
        return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")

    @app.get("/documents/{document_id}/pages/{page}.jpg")
    def page_image(_: CurrentUser, document_id: int, page: int) -> FileResponse:
        document_or_404(document_id)
        path = page_image_path(config.files_dir, document_id, page)
        if not path.exists():
            raise HTTPException(404, "page inconnue")
        return FileResponse(path, media_type="image/jpeg")

    # --- Pages web -----------------------------------------------------------------------

    def document_list(
        user: User,
        request: Request,
        status: str | None,
        q: str | None,
        page: int,
        size: int,
    ) -> HTMLResponse:
        total = store.count_documents(status, search=q)
        pages = max(1, -(-total // size))

        def link(number: int) -> str:
            params = {"status": status, "q": q, "size": size, "page": number}
            query = urlencode({k: v for k, v in params.items() if v})
            return f"{request.url.path}?{query}"

        return TEMPLATES.TemplateResponse(
            request,
            "dashboard.html",
            {
                "user": user,
                "counts": store.counts(),
                "documents": store.documents(status, size, offset=(page - 1) * size, search=q),
                "status": status,
                "q": q or "",
                "size": size,
                "page": page,
                "pages": pages,
                "total": total,
                "previous": link(page - 1) if page > 1 else None,
                "next": link(page + 1) if page < pages else None,
            },
        )

    @app.get("/", response_class=HTMLResponse)
    def dashboard(
        user: CurrentUser,
        request: Request,
        status: str | None = None,
        q: str | None = None,
        page: PageNumber = 1,
        size: PageSize = PAGE_SIZE,
    ) -> HTMLResponse:
        return document_list(user, request, status, q, page, size)

    @app.post("/upload")
    def upload_form(
        user: CurrentUser, files: Annotated[list[UploadFile], File()]
    ) -> RedirectResponse:
        for upload in files:
            if upload.filename:
                save_upload(upload, user)
        return RedirectResponse("/", status_code=303)

    @app.get("/review", response_class=HTMLResponse)
    def review_queue(
        user: CurrentUser,
        request: Request,
        q: str | None = None,
        page: PageNumber = 1,
        size: PageSize = PAGE_SIZE,
    ) -> HTMLResponse:
        return document_list(user, request, "needs_review", q, page, size)

    @app.get("/documents/{document_id}", response_class=HTMLResponse)
    def document_page(
        user: CurrentUser, request: Request, document_id: int, error: str | None = None
    ) -> HTMLResponse:
        row = document_or_404(document_id)
        data = detail(row)
        fields = []
        stored = store.extraction(row.id)
        issues_by_field: dict[str | None, list[dict[str, Any]]] = {}
        for issue in data.get("issues", []):
            issues_by_field.setdefault(issue["field"], []).append(issue)
        if stored is not None:
            for path, label, kind in EDITABLE_FIELDS:
                field_issues = issues_by_field.get(path, [])
                blocking = [i for i in field_issues if i["severity"] in ("error", "warning")]
                fields.append(
                    {
                        "path": path,
                        "label": label,
                        "kind": kind,
                        "value": as_text(get_field(stored.invoice, path)),
                        "raw": data["evidence"].get(path, {}).get("value"),
                        "confidence": data["confidence"].get(path),
                        "issues": field_issues,
                        "flagged": bool(blocking),
                        "core": path in CORE_FIELDS,
                    }
                )
        general = [
            i
            for path, items in issues_by_field.items()
            if path not in {p for p, _, _ in EDITABLE_FIELDS} and line_path(path or "") is None
            for i in items
        ]
        lines = []
        if stored is not None:
            for n, item in enumerate(stored.invoice.line_items):
                lines.append(
                    {
                        attr: {
                            "path": f"line_items.{n}.{attr}",
                            "value": as_text(getattr(item, attr)),
                            "issues": issues_by_field.get(f"line_items.{n}.{attr}", []),
                        }
                        for attr in LINE_FIELDS
                    }
                )
        boxes = [
            {
                "field": path,
                "page": w["page"],
                "bbox": w["bbox"],
                "flagged": any(f["flagged"] for f in fields if f["path"] == path),
            }
            for path, ev in data.get("evidence", {}).items()
            for w in ev["words"]
        ]
        return TEMPLATES.TemplateResponse(
            request,
            "document.html",
            {
                "user": user,
                "doc": data,
                "fields": fields,
                "lines": lines,
                "general_issues": general,
                "boxes": boxes,
                "error": error,
            },
        )

    @app.post("/documents/{document_id}/review")
    async def review_form(
        user: CurrentUser, request: Request, document_id: int
    ) -> RedirectResponse:
        form = await request.form()
        approve = form.get("action") == "approve"
        reason = str(form.get("override_reason", "")) or None
        editable = {path for path, _, _ in EDITABLE_FIELDS}
        values = {
            path: str(value)
            for path, value in form.items()
            if path in editable or line_path(path) is not None
        }
        seen = str(form.get("version", ""))
        try:
            review(
                document_id, values, user, approve, reason, int(seen) if seen.isdigit() else None
            )
        except HTTPException as exc:
            query = urlencode({"error": str(exc.detail)})
            return RedirectResponse(f"/documents/{document_id}?{query}", status_code=303)
        return RedirectResponse(f"/documents/{document_id}", status_code=303)

    @app.post("/documents/{document_id}/reject")
    async def reject_form(
        user: CurrentUser, request: Request, document_id: int
    ) -> RedirectResponse:
        form = await request.form()
        reason = str(form.get("reason", ""))
        try:
            if len(reason) > MAX_REASON:
                raise HTTPException(422, f"motif trop long ({MAX_REASON} caractères au plus)")
            reject(document_id, user, reason)
        except HTTPException as exc:
            query = urlencode({"error": str(exc.detail)})
            return RedirectResponse(f"/documents/{document_id}?{query}", status_code=303)
        return RedirectResponse(f"/documents/{document_id}", status_code=303)

    @app.get("/vendors", response_class=HTMLResponse)
    def vendors_page(user: CurrentUser, request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request, "vendors.html", {"user": user, "vendors": store.vendors()}
        )

    @app.post("/documents/{document_id}/retry")
    def retry_form(user: CurrentUser, document_id: int) -> RedirectResponse:
        retry(document_id, user)
        return RedirectResponse(f"/documents/{document_id}", status_code=303)

    return app
