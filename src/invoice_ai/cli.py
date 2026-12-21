"""Interface en ligne de commande : `invoice-ai <commande>`."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import shutil
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from invoice_ai.doctor import Environment
    from invoice_ai.domain.circuit import ApprovalLevels, Company
    from invoice_ai.storage.db import Store


def cmd_synth(args: argparse.Namespace) -> int:
    from invoice_ai.synth import generate

    files = generate(
        args.n,
        Path(args.out),
        seed=args.seed,
        scan_ratio=args.scan_ratio,
        anomaly_ratio=args.anomaly_ratio,
        ref_date=date.fromisoformat(args.ref_date) if args.ref_date else None,
        french=args.french,
    )
    kinds = Counter(f.document.suffix for f in files)
    anomalies = Counter(a for f in files for a in f.invoice.anomalies)
    print(f"{len(files)} factures dans {args.out} : {dict(kinds)}")
    print(f"anomalies plantées : {dict(anomalies) or 'aucune'}")
    for f in files:
        flags = ",".join(f.invoice.anomalies) or "-"
        print(f"  {f.document.name:14} {f.invoice.language} {f.invoice.template:8} {flags}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    """Valide une facture synthétique en simulant une extraction parfaite (oracle)."""
    import json

    from invoice_ai.domain.decision import decide
    from invoice_ai.domain.normalize import normalize
    from invoice_ai.domain.rules import RuleContext, validate
    from invoice_ai.synth.model import SynthInvoice
    from invoice_ai.synth.raw import oracle_raw

    truth = json.loads(Path(args.truth).read_text(encoding="utf-8"))
    raw = oracle_raw(SynthInvoice.from_truth(truth))
    result = normalize(raw)
    issues = result.issues + validate(
        result.invoice, RuleContext(today=date.fromisoformat(truth["ref_date"]))
    )
    decision = decide(issues)
    print("brut (tel qu'imprimé) :", raw.model_dump_json(exclude_none=True))
    print("normalisé :", result.invoice.model_dump_json(exclude_none=True))
    print(f"anomalies plantées : {truth['anomalies'] or 'aucune'}")
    for issue in issues:
        print(f"  [{issue.severity}] {issue.code} ({issue.field}) : {issue.message}")
    print(f"décision : {decision.status}")
    return 0


def cmd_ocr(args: argparse.Namespace) -> int:
    from invoice_ai.ocr import load_document

    doc = load_document(Path(args.file))
    print(f"source : {doc.kind} ({len(doc.pages)} page(s))")
    print(f"mots : {len(doc.words)}")
    print(f"confiance moyenne : {doc.mean_confidence:.3f}")
    print()
    print(doc.text)
    return 0


def cmd_process(args: argparse.Namespace) -> int:
    """Traite des factures (fichiers ou dossiers) de bout en bout, sans base de données."""
    import json

    from invoice_ai.domain.rules import RuleContext
    from invoice_ai.extraction import config as model_config
    from invoice_ai.extraction.extractor import LlmExtractor
    from invoice_ai.ocr import load_document
    from invoice_ai.pipeline import process_document
    from invoice_ai.storage.db import match_key

    files: list[Path] = []
    for item in map(Path, args.paths):
        if item.is_dir():
            files += sorted(p for p in item.iterdir() if p.suffix.lower() in DOCUMENT_SUFFIXES)
        else:
            files.append(item)
    try:
        client = model_config.model_client(os.environ)
    except ValueError as exc:
        print(f"refusé : {exc}", file=sys.stderr)
        return 1
    if client.data_notice:
        print(f"attention : {client.data_notice}", file=sys.stderr)
    extractor = LlmExtractor(client=client)
    seen: set[tuple[str | None, str | None]] = set()
    today = datetime.now().astimezone().date()
    for path in files:
        context = RuleContext(
            today=today, is_duplicate=lambda v, n: (match_key(v), match_key(n)) in seen
        )
        result = process_document(path, loader=load_document, extractor=extractor, context=context)
        if result.invoice is not None:
            seen.add(
                (match_key(result.invoice.vendor.name), match_key(result.invoice.invoice_number))
            )
        timings = " ".join(f"{k}={v:.1f}s" for k, v in result.timings.items())
        print(f"== {path.name} : {result.status.upper()} ({timings})")
        if result.error:
            print(f"   erreur : {result.error}")
        if args.json and result.invoice is not None:
            print(json.dumps(result.invoice.model_dump(mode="json"), ensure_ascii=False, indent=2))
        elif result.invoice is not None:
            inv = result.invoice
            print(
                f"   n° {inv.invoice_number} | {inv.invoice_date} | {inv.vendor.name} | "
                f"{inv.total} {inv.currency}"
            )
        confidence = result.field_confidence()
        for issue in result.issues:
            if issue.severity == "info":
                continue
            conf = confidence.get(issue.field or "")
            conf_text = f" [confiance {conf:.0%}]" if conf is not None else ""
            print(
                f"   [{issue.severity}] {issue.code} ({issue.field}){conf_text} : {issue.message}"
            )
    return 0


def _git_sha() -> str | None:
    """Commit du code mesuré, s'il tourne depuis un dépôt git ; None sinon."""
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else None


def cmd_eval(args: argparse.Namespace) -> int:
    import json

    from invoice_ai.evaluation import Case, evaluate
    from invoice_ai.extraction.extractor import LlmExtractor
    from invoice_ai.extraction.ollama import OllamaClient
    from invoice_ai.ocr import load_document

    client = OllamaClient(model=args.model) if args.model else OllamaClient()
    if not client.is_available():
        print(f"Ollama ou le modèle {client.model} indisponible", file=sys.stderr)
        return 2

    def progress(case: Case) -> None:
        flag = " ERREUR SILENCIEUSE" if case.silent_error else ""
        wrong = f" faux={','.join(case.wrong_fields)}" if case.wrong_fields else ""
        print(f"{case.name:14} {case.kind:4} {case.status:12}{wrong}{flag}", flush=True)

    folder = Path(args.folder)
    report = evaluate(
        folder,
        loader=load_document,
        extractor=LlmExtractor(client=client),
        on_case=progress,
        limit=args.limit,
    )
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d-%H%M")
    out = Path(args.out or f"reports/eval-{stamp}.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    title = f"Évaluation {stamp} : {folder} avec {client.model}"
    out.write_text(report.markdown(title), encoding="utf-8", newline="\n")
    print(report.markdown(title))
    print(f"rapport : {out}")
    if args.json:
        raw: dict[str, object] = {"cases": report.cases_json()}
        if args.seed is not None:
            raw["seed"] = args.seed
        sha = _git_sha()
        if sha:
            raw["sha"] = sha
        json_out = Path(args.json)
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8", newline="\n")
        print(f"résultats bruts : {json_out}")
    summary = report.summary()
    return 0 if summary["silent_errors"] == 0 else 1


def configure_logging(path: Path) -> None:
    """Journal applicatif : console et fichier tournant (5 × 5 Mo) à côté de la base."""
    from logging.handlers import RotatingFileHandler

    path.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(),
        RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s : %(message)s",
        handlers=handlers,
        force=True,
    )


def cmd_serve(args: argparse.Namespace) -> int:
    """Refuse de démarrer si une autre instance tient déjà ce dossier de données."""
    from invoice_ai.storage.lock import InstanceLocked, instance_lock

    data = Path(args.data)
    try:
        with instance_lock(data):
            return _serve(args, data)
    except InstanceLocked as exc:
        print(f"refusé : {exc}", file=sys.stderr)
        return 1


def _serve(args: argparse.Namespace, data: Path) -> int:
    import uvicorn

    from invoice_ai import reception
    from invoice_ai.api.app import AppConfig, create_app
    from invoice_ai.doctor import describe, startup_report
    from invoice_ai.extraction import config as model_config
    from invoice_ai.extraction.extractor import LlmExtractor
    from invoice_ai.ocr.loader import load_document_with_images
    from invoice_ai.retention import RetentionPolicy
    from invoice_ai.storage.db import MAX_ATTEMPTS, Store
    from invoice_ai.worker import Worker

    # Lu une fois, avant tout sous-processus (Tesseract de startup_report compris) : aucun
    # n'hérite du mot de passe IMAP.
    environment = dict(os.environ)
    os.environ.pop("INVOICE_AI_IMAP_PASSWORD", None)
    try:
        client = model_config.model_client(os.environ)
    except ValueError as exc:
        print(f"refusé : {exc}", file=sys.stderr)
        return 1
    report = startup_report(doctor_environment(args))
    for line in describe(report):
        print(line, file=sys.stderr)
    if not report.ok:
        print(
            "refusé : corriger les points BLOQUANT ci-dessus (invoice-ai doctor)", file=sys.stderr
        )
        return 1
    try:
        company = company_from_env(os.environ)
    except ValueError as exc:
        print(f"refusé : INVOICE_AI_COMPANY_* : {exc}", file=sys.stderr)
        return 1
    configure_logging(data / "invoice-ai.log")
    log = logging.getLogger(__name__)
    if client.data_notice:
        log.warning("%s", client.data_notice)
    store = Store(data / "invoice-ai.sqlite3")
    try:
        receivers = reception.receivers(environment, store, data / "files")
    except (ValueError, OSError) as exc:
        print(f"refusé : réception automatique, {exc}", file=sys.stderr)
        return 1
    for receiver in receivers:
        log.info("réception automatique : %s activée", receiver.label)
    if not client.is_available():
        log.warning(
            "le modèle ne sert pas (%s) : chaque document déposé passera en échec après %s essais",
            client.status(),
            MAX_ATTEMPTS,
        )
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=LlmExtractor(client=client),
        model=client.model,
        auto_approve_max=args.auto_approve_max,
        approval_levels=args.approval_levels,
        company=company,
    )
    config = AppConfig(
        store=store,
        files_dir=data / "files",
        worker=worker,
        background_workers=args.workers,
        allowed_hosts=("localhost", "127.0.0.1", *args.allowed_host),
        secure_cookies=args.secure_cookies,
        model_available=client.is_available,
        model_status=client.status,
        metrics_token=os.environ.get("INVOICE_AI_METRICS_TOKEN") or None,
        alert_webhook=os.environ.get("INVOICE_AI_ALERT_WEBHOOK") or None,
        retention=RetentionPolicy(work_days=args.work_retention_days),
        data_notice=client.data_notice,
        receivers=tuple(receivers),
    )
    if store.user_count() == 0:
        print(f"aucun compte : invoice-ai user add NOM --role approver --data {data}")
    uvicorn.run(create_app(config), host=args.host, port=args.port)
    return 0


def _ask_password() -> str | None:
    """Saisie masquée et confirmée ; `--password-stdin` pour les scripts d'installation."""
    password = getpass.getpass("Mot de passe : ")
    if getpass.getpass("Encore : ") != password:
        print("les deux saisies diffèrent", file=sys.stderr)
        return None
    return password


def _password(args: argparse.Namespace) -> str | None:
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    return _ask_password()


def _store(args: argparse.Namespace) -> Store:
    from invoice_ai.storage.db import Store

    return Store(Path(args.data) / "invoice-ai.sqlite3")


def cmd_user(args: argparse.Namespace) -> int:
    store = _store(args)
    try:
        if args.user_command == "list":
            for u in store.users():
                state = "actif" if u.active else "désactivé"
                print(f"{u.username:20} {u.role:9} {state}")
            return 0
        if args.user_command in ("add", "passwd"):
            password = _password(args)
            if password is None:
                return 1
            if args.user_command == "add":
                store.add_user(args.username, password, args.role)
            else:
                store.set_password(args.username, password)
        elif args.user_command == "role":
            store.set_role(args.username, args.role)
        else:
            store.set_active(args.username, args.user_command == "enable")
    except (ValueError, sqlite3.IntegrityError) as exc:
        print(f"refusé : {exc}", file=sys.stderr)
        return 1
    if args.user_command == "add":
        print(f"{args.username} : compte créé ({args.role})")
    else:
        print(f"{args.username} : {args.user_command} fait ; ses sessions ouvertes sont fermées")
    return 0


COMPANY_ENV = ("INVOICE_AI_COMPANY_SIREN", "INVOICE_AI_COMPANY_VAT", "INVOICE_AI_COMPANY_NAME")


def company_from_env(environ: Mapping[str, str]) -> Company | None:
    """Entreprise destinataire imposée par l'environnement (elle prime sur `invoice-ai company
    set`) ; None si aucune variable n'est posée. Lève `ValueError` sur une clé fausse."""
    from invoice_ai.domain.circuit import parse_company

    siren, vat, name = (environ.get(key, "").strip() or None for key in COMPANY_ENV)
    if siren is None and vat is None and name is None:
        return None
    return parse_company(siren, vat, name)


def cmd_company(args: argparse.Namespace) -> int:
    """Entreprise à qui les factures doivent être adressées (O8)."""
    from invoice_ai.domain.circuit import parse_company

    store = _store(args)
    if args.company_command == "show":
        company = store.company()
        if company is None:
            print("aucune entreprise réglée : le destinataire des factures n'est pas contrôlé")
        else:
            print(
                f"SIREN {company.siren or '-'} · TVA {company.vat_id or '-'} · {company.name or '-'}"
            )
        return 0
    if args.company_command == "clear":
        store.set_company(None, args.par)
        print("entreprise effacée : le destinataire des factures n'est plus contrôlé")
        return 0
    try:
        company = parse_company(args.siren, args.vat, args.name)
    except ValueError as exc:
        print(f"refusé : {exc}", file=sys.stderr)
        return 1
    store.set_company(company, args.par)
    print(f"entreprise réglée : SIREN {company.siren} · TVA {company.vat_id or '-'}")
    return 0


def approval_levels(text: str) -> ApprovalLevels:
    """Type argparse de `--approval-levels` : une erreur devient un message d'usage."""
    from invoice_ai.domain.circuit import parse_levels

    try:
        return parse_levels(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def doctor_environment(args: argparse.Namespace) -> Environment:
    from invoice_ai.doctor import system_environment

    return system_environment(Path(args.data))


def cmd_doctor(args: argparse.Namespace) -> int:
    from invoice_ai.doctor import describe, run_doctor

    report = run_doctor(doctor_environment(args))
    for line in describe(report):
        print(line)
    return 0 if report.ok else 1


def cmd_export(args: argparse.Namespace) -> int:
    """Seules les factures approuvées sortent, et une seule fois sauf `--again`. Le texte est
    entièrement calculé avant de réserver les numéros : une facture fausse n'en consomme pas."""
    from invoice_ai.export import (
        ExportError,
        ExportSettings,
        csv_text,
        exportable,
        fec_text,
    )
    from invoice_ai.worker import local_today

    out = Path(args.out)
    if out.exists():
        print(f"refusé : {out} existe déjà", file=sys.stderr)
        return 1
    store = _store(args)
    rows = store.exportable(again=args.again, fmt=args.export_format)
    today = local_today()
    try:
        if args.export_format == "fec":
            settings = ExportSettings(
                journal_code=args.journal,
                expense_account=args.expense_account,
                vat_account=args.vat_account,
                supplier_account=args.supplier_account,
                separator="|" if args.separator == "pipe" else "\t",
            )
        else:
            settings = ExportSettings()
        # Écartées, pas exportées : elles restent à exporter une fois corrigées. Le CSV écarte
        # les mêmes factures que le FEC.
        rows, rejected = exportable(
            rows, settings, today, store.issue_codes([doc_id for doc_id, _ in rows])
        )
        for reason in rejected:
            print(f"écartée : {reason}", file=sys.stderr)
        if args.export_format == "fec":
            fec_text(rows, settings, first_number=1, valid_date=today)  # contrôle seul
            first = store.record_export([doc_id for doc_id, _ in rows], "fec") if rows else 1
            text = fec_text(rows, settings, first_number=first, valid_date=today)
        else:
            columns = [c.strip() for c in args.columns.split(",") if c.strip()]
            text = csv_text(rows, columns, separator=args.separator, decimal=args.decimal)
            if rows:
                store.record_export([doc_id for doc_id, _ in rows], "csv")
    except ExportError as exc:
        print(f"refusé : {exc}", file=sys.stderr)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(rows)} facture(s) exportée(s) : {out}")
    return 0


def cmd_audit_verify(args: argparse.Namespace) -> int:
    """Recalcule la chaîne du journal. Noter l'empreinte de tête hors de la machine (cahier,
    courriel) permet aussi de détecter une troncature : une chaîne raccourcie reste cohérente."""
    from invoice_ai.storage.db import Store

    path = Path(args.data) / "invoice-ai.sqlite3"
    if not path.is_file():
        print(f"refusé : {path} introuvable", file=sys.stderr)
        return 1
    report = Store(path, migrate=False).verify_audit_log()
    for problem in report.problems:
        print(f"ALTÉRATION : {problem}")
    state = "intègre" if report.ok else "ALTÉRÉ"
    print(f"journal {state} : {report.entries} entrées, tête {report.head}")
    return 0 if report.ok else 1


def cmd_purge(args: argparse.Namespace) -> int:
    from invoice_ai.retention import RetentionPolicy, purge
    from invoice_ai.storage.db import Store

    data = Path(args.data)
    store = Store(data / "invoice-ai.sqlite3")
    policy = RetentionPolicy(work_days=args.work_retention_days)
    report = purge(store, data / "files", policy, datetime.now(UTC))
    print(
        f"purge : données de travail effacées pour {len(report.work)} document(s), "
        f"{len(report.erased)} pièce(s) échue(s) effacée(s)"
    )
    return 0


def cmd_erase(args: argparse.Namespace) -> int:
    from invoice_ai.retention import ErasureRefused, erase_on_request
    from invoice_ai.storage.db import Store

    data = Path(args.data)
    store = Store(data / "invoice-ai.sqlite3")
    try:
        erase_on_request(store, data / "files", args.document, reason=args.motif, by=args.par)
    except ErasureRefused as exc:
        print(f"refusé : {exc}", file=sys.stderr)
        return 1
    print(f"document {args.document} supprimé ; la suppression est au journal")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    """Base et fichiers d'une sauvegarde remis en place, puis base migrée et journal vérifié. Une
    base présente n'est remplacée qu'avec `--replace`, après avoir été mise de côté. Le service
    doit être arrêté pendant la restauration."""
    from invoice_ai.storage.db import Store

    source, data = Path(args.source), Path(args.data)
    saved = source / "invoice-ai.sqlite3"
    if not saved.is_file():
        print(f"refusé : pas de base dans {source}", file=sys.stderr)
        return 1
    target = data / "invoice-ai.sqlite3"
    if target.exists():
        if not args.replace:
            print(f"refusé : {target} existe (--replace pour la remplacer)", file=sys.stderr)
            return 1
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        Store(target, migrate=False).backup(data / "avant-restauration" / f"{stamp}.sqlite3")
        for suffix in ("", "-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
    Store(saved, migrate=False).backup(target)
    if (source / "files").is_dir():
        shutil.copytree(source / "files", data / "files", dirs_exist_ok=True)
    report = Store(target).verify_audit_log()
    state = "intègre" if report.ok else "ALTÉRÉ"
    print(f"restauré depuis {source} : journal {state} ({report.entries} entrées)")
    for problem in report.problems:
        print(f"ALTÉRATION : {problem}")
    return 0 if report.ok else 1


def cmd_anonymise(args: argparse.Namespace) -> int:
    from invoice_ai.domain.anonymize import MIN_TERM
    from invoice_ai.ocr.redact import redact

    for term in args.masquer:
        if len(term.strip()) < MIN_TERM:
            print(f"« {term} » ignoré : moins de {MIN_TERM} caractères")
    out = Path(args.out)
    table = Path(args.table) if args.table else out.with_name(out.name + "-correspondance.csv")
    rows, failed = ["origine;lot"], 0
    for number, name in enumerate(args.files, start=1):
        target = out / f"lot-{number:03d}.pdf"
        try:
            report = redact(Path(name), target, args.masquer)
        except (OSError, ValueError) as exc:
            print(f"{target.name} : échec ({type(exc).__name__})")
            failed += 1
            continue
        rows.append(f"{Path(name).name};{target.name}")
        masked = ", ".join(f"{kind} {n}" for kind, n in report.masked.items()) or "rien"
        print(f"{target.name} ({report.pages} page(s)) : {masked}")
    table.parent.mkdir(parents=True, exist_ok=True)
    table.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"correspondance : {table} (à garder chez le client, ne sort pas avec le lot)")
    print(
        "À relire page par page avant de sortir le lot : un nom sans civilité ni terme donné reste."
    )
    return 1 if failed else 0


def cmd_backup(args: argparse.Namespace) -> int:
    """Base (copie cohérente) et fichiers déposés. La clé de session n'est pas copiée : une
    sauvegarde volée ne permet pas d'ouvrir une session ; après restauration, il suffit de se
    reconnecter."""
    data = Path(args.data)
    target = Path(args.out) / datetime.now().astimezone().strftime("invoice-ai-%Y%m%d-%H%M%S")
    if target.exists():
        print(f"refusé : {target} existe déjà", file=sys.stderr)
        return 1
    _store(args).backup(target / "invoice-ai.sqlite3")
    if (data / "files").is_dir():
        shutil.copytree(data / "files", target / "files")
    print(f"sauvegarde : {target}")
    return 0


DOCUMENT_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="invoice-ai", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    synth = sub.add_parser("synth", help="générer des factures synthétiques avec vérité terrain")
    synth.add_argument("--n", type=int, default=20)
    synth.add_argument("--out", default="data/synth")
    synth.add_argument("--seed", type=int, default=7)
    synth.add_argument("--scan-ratio", type=float, default=0.5)
    synth.add_argument("--anomaly-ratio", type=float, default=0.25)
    synth.add_argument("--ref-date", help="date de référence AAAA-MM-JJ (défaut : aujourd'hui)")
    synth.add_argument(
        "--french",
        action="store_true",
        help="factures françaises complètes : plusieurs taux de TVA, avoirs, acomptes et soldes, "
        "remise globale, SIREN et SIRET, mentions légales et mentions de la réforme",
    )
    synth.set_defaults(func=cmd_synth)

    check = sub.add_parser("validate", help="valider une facture synthétique (extraction oracle)")
    check.add_argument("truth", help="fichier .truth.json produit par `synth`")
    check.set_defaults(func=cmd_validate)

    ocr = sub.add_parser("ocr", help="lire un PDF ou une image : texte et confiance moyenne")
    ocr.add_argument("file")
    ocr.set_defaults(func=cmd_ocr)

    process = sub.add_parser("process", help="traiter des factures (OCR + LLM + validation)")
    process.add_argument("paths", nargs="+", help="fichiers ou dossiers")
    process.add_argument("--json", action="store_true", help="afficher la facture normalisée")
    process.set_defaults(func=cmd_process)

    ev = sub.add_parser("eval", help="banc d'évaluation sur un dossier généré par `synth`")
    ev.add_argument("folder")
    ev.add_argument("--limit", type=int)
    ev.add_argument("--model", help="modèle Ollama (défaut : INVOICE_AI_MODEL ou qwen2.5:7b)")
    ev.add_argument("--out", help="fichier du rapport (défaut : reports/eval-<date>.md)")
    ev.add_argument(
        "--json", help="écrit aussi le résultat brut par document (nom, statut, champs, motifs)"
    )
    ev.add_argument("--seed", type=int, help="graine du lot, recopiée dans le JSON")
    ev.set_defaults(func=cmd_eval)

    serve = sub.add_parser("serve", help="lancer l'API et l'interface de révision")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--data", default="data/app", help="dossier de la base et des fichiers")
    serve.add_argument("--workers", type=int, default=1, help="travailleurs de file")
    serve.add_argument(
        "--work-retention-days",
        type=int,
        default=90,
        help="jours avant la purge du texte OCR et des images (RGPD)",
    )
    serve.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        help="nom d'hôte accepté en plus de localhost (répétable), ex. factures.intranet",
    )
    serve.add_argument(
        "--secure-cookies", action="store_true", help="cookie de session HTTPS seulement"
    )
    serve.add_argument(
        "--auto-approve-max",
        type=Decimal,
        default=Decimal(10000),
        help="total au-delà duquel un humain approuve toujours (défaut : 10000)",
    )
    serve.add_argument(
        "--approval-levels",
        type=approval_levels,
        default=(),
        help="seuils TTC à plusieurs approbateurs distincts, ex. 5000:2,20000:3",
    )
    serve.set_defaults(func=cmd_serve)

    user = sub.add_parser("user", help="gérer les comptes")
    user_sub = user.add_subparsers(dest="user_command", required=True)
    actions = {
        "add": "créer un compte (mot de passe demandé)",
        "passwd": "changer le mot de passe",
        "role": "changer le rôle",
        "disable": "désactiver un compte (ses sessions tombent)",
        "enable": "réactiver un compte",
        "list": "lister les comptes",
    }
    for name, text in actions.items():
        action = user_sub.add_parser(name, help=text)
        if name != "list":
            action.add_argument("username")
        if name in ("add", "role"):
            default = "reviewer" if name == "add" else None
            action.add_argument(
                "--role", choices=["reviewer", "approver"], default=default, required=name == "role"
            )
        if name in ("add", "passwd"):
            action.add_argument(
                "--password-stdin", action="store_true", help="lire le mot de passe sur stdin"
            )
        action.add_argument("--data", default="data/app", help="dossier de la base")
        action.set_defaults(func=cmd_user)

    company = sub.add_parser("company", help="entreprise destinataire des factures (SIREN, TVA)")
    company_sub = company.add_subparsers(dest="company_command", required=True)
    company_set = company_sub.add_parser("set", help="régler l'entreprise (SIREN ou n° de TVA)")
    company_set.add_argument("--siren")
    company_set.add_argument("--vat", help="n° de TVA intracommunautaire")
    company_set.add_argument("--name", help="raison sociale")
    company_sub.add_parser("show", help="afficher le réglage")
    company_sub.add_parser("clear", help="ne plus contrôler le destinataire")
    for action in company_sub.choices.values():
        action.add_argument("--par", default="ligne de commande", help="qui fait le réglage")
        action.add_argument("--data", default="data/app")
        action.set_defaults(func=cmd_company)

    purge_cmd = sub.add_parser("purge", help="appliquer la durée de rétention maintenant (RGPD)")
    purge_cmd.add_argument("--data", default="data/app")
    purge_cmd.add_argument("--work-retention-days", type=int, default=90)
    purge_cmd.set_defaults(func=cmd_purge)

    erase = sub.add_parser("erase", help="supprimer un document sur demande (RGPD)")
    erase.add_argument("document", type=int)
    erase.add_argument("--motif", required=True)
    erase.add_argument("--par", required=True, help="qui demande ou exécute la suppression")
    erase.add_argument("--data", default="data/app")
    erase.set_defaults(func=cmd_erase)

    restore = sub.add_parser("restore", help="restaurer une sauvegarde de `backup`")
    restore.add_argument("--from", dest="source", required=True, help="dossier de la sauvegarde")
    restore.add_argument("--data", default="data/app")
    restore.add_argument(
        "--replace", action="store_true", help="remplacer la base présente (mise de côté avant)"
    )
    restore.set_defaults(func=cmd_restore)

    backup = sub.add_parser("backup", help="sauvegarder la base et les fichiers déposés")
    backup.add_argument("--data", default="data/app")
    backup.add_argument("--out", default="backups", help="dossier des sauvegardes")
    backup.set_defaults(func=cmd_backup)

    doctor = sub.add_parser(
        "doctor", help="diagnostiquer l'installation (code 1 si un point bloque)"
    )
    doctor.add_argument("--data", default="data/app")
    doctor.set_defaults(func=cmd_doctor)

    export = sub.add_parser("export", help="exporter les factures approuvées (FEC ou CSV)")
    export_sub = export.add_subparsers(dest="export_format", required=True)
    fec = export_sub.add_parser("fec", help="fichier des écritures comptables (art. A47 A-1 LPF)")
    fec.add_argument("--separator", choices=("pipe", "tab"), default="pipe")
    for name, accounts in (
        ("--journal", "HA"),
        ("--expense-account", "607000"),
        ("--vat-account", "445660"),
        ("--supplier-account", "401000"),
    ):
        fec.add_argument(name, default=accounts)
    csv = export_sub.add_parser("csv", help="CSV aux colonnes choisies")
    csv.add_argument("--columns", default="id,numero,date,fournisseur,ht,tva,ttc,devise")
    csv.add_argument("--separator", default=";")
    csv.add_argument("--decimal", default=",")
    for parser_ in (fec, csv):
        parser_.add_argument("--out", required=True, help="fichier à créer (jamais écrasé)")
        parser_.add_argument("--again", action="store_true", help="réexporter les déjà exportées")
        parser_.add_argument("--data", default="data/app")
        parser_.set_defaults(func=cmd_export)

    anonymise = sub.add_parser(
        "anonymise", help="caviarder de vraies factures pour le lot du pilote (PDF sans texte)"
    )
    anonymise.add_argument("files", nargs="+", help="PDF ou images à caviarder")
    anonymise.add_argument("--out", required=True, help="dossier des PDF caviardés")
    anonymise.add_argument(
        "--masquer",
        action="append",
        default=[],
        help="texte à masquer en plus (nom du client, adresse) ; répétable",
    )
    anonymise.add_argument(
        "--table", help="CSV origine -> lot, à garder chez le client (défaut : à côté de --out)"
    )
    anonymise.set_defaults(func=cmd_anonymise)

    audit = sub.add_parser("audit", help="journal d'audit")
    audit_sub = audit.add_subparsers(dest="audit_command", required=True)
    verify = audit_sub.add_parser("verify", help="vérifier la chaîne du journal d'audit")
    verify.add_argument("--data", default="data/app")
    verify.set_defaults(func=cmd_audit_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
