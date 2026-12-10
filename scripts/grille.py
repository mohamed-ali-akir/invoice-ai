"""Note code de GRILLE.md, calculée à partir de preuves que ce script exécute lui-même.

Usage (racine du dépôt, Git Bash) :
    .venv/Scripts/python scripts/grille.py --rapide      # à chaque tour
    .venv/Scripts/python scripts/grille.py               # complet, avant chaque juge (Ollama requis)
    .venv/Scripts/python scripts/grille.py --brouillon   # arbre non propre ou hors main : note indicative

Écrit `reports/grille.json` (points, pour la boucle) et `reports/grille-preuves.json`
(réussi / échoué par preuve, sans points, pour le juge).

Ce que le script fait lui-même, pour ne rien croire sur parole :
- garde : ruff, format, mypy, import-linter, et une seule passe pytest (greffon + rapport JUnit
  hors du dépôt + couverture) ; run de CI du commit terminé et vert ; arbre propre et
  HEAD = origin/main (sinon `--brouillon`) ; empreintes de `GRILLE.sha256` ;
- mesure B2/B3 (complet) : tire la graine (`secrets`), l'inscrit dans `GRAINES.md` avec le SHA,
  génère le lot par `scripts/lot_grille.py`, lance `invoice-ai eval --json`, relit les vérités ;
- débit B5 (complet) : lance `scripts/debit.py --json` ;
- mutation E3 (complet) : lance `scripts/mutate.py --json` ; audit C5 : lance `pip_audit`.

Règles (plus strictes que GRILLE.md, la note retenue étant le minimum script/juge) :
- un cas passe si au moins un test le porte et si **tous** ses tests passent (sauté, xfail ou
  absent = échec) ; un test ne porte qu'un marqueur `grille`, posé sur la fonction elle-même ;
- tout : chaque cas passe et les tests conservés passent ; moitié : au moins la moitié des cas
  (A1 : tous sauf `exemples_officiels`) et les conservés ; les conservés seuls ne rapportent rien.

Marqueur : `@pytest.mark.grille("A1", "xxe")`. Ce fichier sert aussi de greffon pytest (`-p grille`).
Le gel (`--figer`) se fait seulement après une relecture neuve favorable (voir `.claude/BOUCLE.md`).
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".claude" / "boucle"
SHA_FILE = ROOT / "GRILLE.sha256"

# --- Liste fermée des preuves -------------------------------------------------------------------

POINTS = {
    "A1": 8, "A2": 8, "A3": 7, "A4": 5, "A5": 4, "A6": 3, "A7": 2,
    "B1": 3, "B2": 6, "B3": 4, "B4": 3, "B5": 2,
    "C1": 3, "C2": 4, "C3": 5, "C4": 4, "C5": 2, "C6": 2,
    "D1": 5, "D2": 3, "D3": 3, "D4": 2, "D5": 2,
    "E1": 4, "E2": 2, "E3": 4,
}  # fmt: skip

CASES: dict[str, tuple[str, ...]] = {
    "A1": ("facturx_embarque", "ubl_seul", "cii_seul", "sans_llm", "memes_regles",
           "ecart_xml_visible", "xxe", "billion_laughs", "xml_trop_gros", "schema_valide",
           "exemples_officiels"),
    "A2": ("tva_multi_taux", "regles_par_taux", "avoir_refers_to", "acompte_net_a_payer",
           "siren_siret_luhn", "remise_globale", "mentions_legales", "mentions_reforme",
           "ancrage_nouveaux_champs", "synth_nouveaux_cas"),
    "A3": ("csv_parametrable", "ecritures_equilibrees", "fec_colonnes", "fec_dates_montants",
           "avoir_sens_inverse", "pas_double_export", "non_approuvee_jamais"),
    "A4": ("dossier_surveille", "imap_tls", "pieces_jointes_types", "une_seule_fois",
           "courriel_sans_piece_jointe", "secret_imap_absent"),
    "A5": ("statut_rejetee", "seuils_multi_niveaux", "table_fournisseurs_ids",
           "import_fournisseurs", "destinataire", "bons_de_commande"),
    "A6": ("lignes_client_modifiables", "relancer_echec", "pagination_recherche_fuseau"),
    "A7": ("langues_de_es_it_nl", "date_ambigue_signalee"),
    "B1": ("port_unique", "mistral_meme_schema", "desactive_par_defaut", "avertissement_sortie",
           "doctor_cle_manquante", "pannes_quota"),
    "B4": ("stabilite", "inv0050", "injoignable_sans_tentative", "attente_croissante"),
    "C1": ("inventaire_routes",),
    "C2": ("ajout_seul", "chainage", "audit_verify"),
    "C3": ("retention_purge", "suppression_demande", "journal_sans_donnees"),
    "C4": ("tva_bloc_fournisseur", "iban_proche_autre_fournisseur", "iban_couche_texte_proche",
           "tva_sans_etiquette", "limite_ip", "alerte_globale"),
    "C5": ("url_http_distante",),
    "C6": ("secrets_absents",),
    "D1": ("verif_demarrage",),
    "D2": ("restauration", "arret_progressif", "sauvegarde_avant_migration"),
    "D3": ("metrics_jeton", "health_cache", "alerte_webhook"),
    "D4": ("revision_concurrente", "seconde_instance"),
    "D5": ("doctor_points", "doctor_code_sortie"),
    "E2": ("anonymisation",),
}  # fmt: skip

LLM_CASES = {("B4", "stabilite")}  # comptent seulement si le test porte aussi `llm` (complet)

CONSERVED: dict[str, tuple[str, ...]] = {
    "A6": ("tests/test_api.py::test_review_page_shows_the_invoice_lines",),
    "B3": ("tests/test_evaluation.py::test_review_for_the_wrong_reason_does_not_count_as_caught",),
    "C1": (
        "tests/test_api.py::test_everything_requires_a_session",
        "tests/test_api.py::test_cross_site_form_post_is_refused",
    ),
    "C4": (
        "tests/test_ocr_security.py",
        "tests/test_approval.py",
        "tests/test_api.py::test_renaming_the_vendor_does_not_hide_a_changed_iban",
    ),
    "C6": ("tests/test_cli.py::test_backup_copies_database_and_files_but_not_the_session_key",),
    "D2": ("tests/test_storage.py::test_old_database_is_migrated_without_losing_data",),
}

DOCS = {
    "C3": ("docs/rgpd/registre-des-traitements.md", "docs/rgpd/contrat-sous-traitance.md",
           "docs/rgpd/chiffrement-du-disque.md"),
    "E2": ("docs/pilote/installation.md", "docs/pilote/fiche-comptable.md",
           "docs/pilote/protocole.md"),
}  # fmt: skip
JUDGE_READS = {"C3", "E1", "E2"}

PUBLIC_ROUTES = {("GET", "/login"), ("POST", "/login"), ("GET", "/health")}

# Fichiers gelés (règle 10). `chemin::nom` gèle une fonction ou une affectation de haut niveau ;
# `chemin::[section]` une section TOML ; `dossier/` tous ses fichiers (hors __pycache__).
FROZEN = (
    "GRILLE.md",
    "scripts/grille.py",
    "scripts/mutate.py",
    "scripts/debit.py",
    "scripts/lot_grille.py",
    "scripts/probes/ood_templates.py",
    "src/invoice_ai/evaluation.py",
    "src/invoice_ai/cli.py::cmd_eval",
    "src/invoice_ai/domain/models.py::CORE_FIELDS",
    "src/invoice_ai/synth/",
    "tests/conftest.py",
    "pyproject.toml::[tool.pytest.ini_options]",
    "tests/test_ocr_security.py",
    "tests/test_approval.py",
    "tests/test_api.py::test_review_page_shows_the_invoice_lines",
    "tests/test_api.py::test_everything_requires_a_session",
    "tests/test_api.py::test_cross_site_form_post_is_refused",
    "tests/test_api.py::test_renaming_the_vendor_does_not_hide_a_changed_iban",
    "tests/test_evaluation.py::test_review_for_the_wrong_reason_does_not_count_as_caught",
    "tests/test_cli.py::test_backup_copies_database_and_files_but_not_the_session_key",
    "tests/test_storage.py::test_old_database_is_migrated_without_losing_data",
)

LOT_SIZE = 150
QUOTAS = {"scan": 0.40, "ood": 0.25, "multi_taux": 0.20, "avoir_acompte": 0.10}
PARTIAL_DOCS = {"avoir", "acompte"}
B3_TYPES = {"line_amount_changed", "invalid_vat", "near_future_date", "unknown_vendor_known_iban",
            "iban_near_known"}  # fmt: skip
MUTATE_MODULES = ("invoice_ai/domain/rules.py", "invoice_ai/domain/approval.py",
                  "invoice_ai/domain/decision.py", "invoice_ai/domain/grounding.py",
                  "invoice_ai/export")  # fmt: skip
DEBIT_FLOORS = {"pdf_text": 150.0, "scan": 100.0, "facturx": 1000.0}
COVERAGE_MIN = 90.0

# --- Greffon pytest -----------------------------------------------------------------------------

_RECORDS: dict[str, dict[str, Any]] = {}


def pytest_collection_modifyitems(items: list[Any]) -> None:
    for item in items:
        own = [tuple(m.args) for m in getattr(item, "own_markers", []) if m.name == "grille"]
        inherited = [m for m in item.iter_markers("grille")]
        llm = any(True for _ in item.iter_markers("llm"))
        _RECORDS[item.nodeid] = {
            "marks": own, "inherited": len(inherited) - len(own), "llm": llm, "outcome": "absent",
        }  # fmt: skip


def pytest_runtest_logreport(report: Any) -> None:
    rec = _RECORDS.setdefault(report.nodeid, {"marks": [], "outcome": "absent"})
    if hasattr(report, "wasxfail"):
        rec["outcome"] = "xfail"
    elif report.skipped:
        rec["outcome"] = "skipped"
    elif report.failed:
        rec["outcome"] = "failed"
    elif report.when == "call" and report.passed and rec["outcome"] == "absent":
        rec["outcome"] = "passed"


def pytest_sessionfinish(session: Any) -> None:
    out = os.environ.get("GRILLE_OUT")
    if out:
        Path(out).write_text(json.dumps(_RECORDS), encoding="utf-8")


# --- Outils -------------------------------------------------------------------------------------


def run(cmd: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", **(env or {})}
    return subprocess.run(
        cmd, cwd=ROOT, env=full_env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False,
    )  # fmt: skip


def _norm(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def fingerprint(spec: str) -> str:
    path, _, name = spec.partition("::")
    target = ROOT / path
    if not target.exists():
        return "absent"  # fichier gelé pas encore écrit : sa création exige relecture et gel
    h = hashlib.sha256()
    if name.startswith("["):
        text = target.read_text(encoding="utf-8").replace("\r\n", "\n")
        m = re.search(rf"^{re.escape(name)}\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
        h.update((m.group(1) if m else "absent").encode())
    elif name:
        tree = ast.parse(target.read_text(encoding="utf-8"))
        nodes = [
            n
            for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name == name)
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") == name for t in n.targets))
        ]
        if len(nodes) != 1:
            return f"{len(nodes)} définitions"
        h.update(ast.dump(nodes[0]).encode())
    elif path.endswith("/"):
        files = [f for f in target.rglob("*") if f.is_file() and "__pycache__" not in f.parts]
        for f in sorted(files, key=lambda f: f.relative_to(ROOT).as_posix()):
            h.update(f.relative_to(ROOT).as_posix().encode())
            h.update(_norm(f.read_bytes()))
    else:
        h.update(_norm(target.read_bytes()))
    return h.hexdigest()


def check_frozen() -> list[str]:
    if not SHA_FILE.exists():
        return ["GRILLE.sha256 absent : grille non figée"]
    want = {}
    for line in SHA_FILE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, spec = line.split(maxsplit=1)
            want[spec.strip()] = digest
    errors = [f"{spec} absent de GRILLE.sha256" for spec in FROZEN if spec not in want]
    errors += [
        f"{spec} modifié sans nouvelle empreinte relue"
        for spec, digest in want.items()
        if fingerprint(spec) != digest
    ]
    return errors


def write_fingerprints() -> None:
    lines = [f"{fingerprint(spec)}  {spec}" for spec in FROZEN]
    SHA_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def git(*args: str) -> str:
    return run(["git", *args]).stdout.strip()


def ci_status(sha: str) -> tuple[str, dict[str, str]]:
    """('vert' | 'rouge' | 'en cours' | 'absent' | 'inconnu', {job: conclusion})."""
    proc = run(["gh", "run", "list", "--commit", sha, "--json", "databaseId,status,conclusion"])
    if proc.returncode != 0:
        return "inconnu", {}
    runs = json.loads(proc.stdout or "[]")
    if not runs:
        return "absent", {}
    jobs: dict[str, str] = {}
    state = "vert"
    for r in runs:
        if r["status"] != "completed":
            state = "en cours"
        elif r["conclusion"] not in ("success", "skipped", "neutral") and state == "vert":
            state = "rouge"
        view = run(["gh", "run", "view", str(r["databaseId"]), "--json", "jobs"])
        if view.returncode == 0:
            for job in json.loads(view.stdout).get("jobs", []):
                jobs[job["name"]] = job.get("conclusion") or job.get("status", "")
    return state, jobs


def job_ok(jobs: dict[str, str], name: str) -> bool:
    hits = [c for j, c in jobs.items() if j == name or j.startswith(name + " (")]
    return bool(hits) and all(c == "success" for c in hits)


def workflows_text() -> str:
    return "\n".join(
        f.read_text(encoding="utf-8") for f in (ROOT / ".github" / "workflows").glob("*.y*ml")
    )


def lower_bound(successes: int, n: int, confidence: float = 0.95) -> float:
    """Borne basse unilatérale (Clopper-Pearson) d'une proportion."""
    if n == 0 or successes == 0:
        return 0.0

    def tail(p: float) -> float:  # P(X >= successes)
        return sum(math.comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(successes, n + 1))

    low, high = 0.0, successes / n
    for _ in range(60):
        mid = (low + high) / 2
        if tail(mid) < 1 - confidence:
            low = mid
        else:
            high = mid
    return low


def upper_bound(errors: int, n: int) -> float:
    return 1.0 - lower_bound(n - errors, n) if n else 1.0


# --- Garde et passe de tests --------------------------------------------------------------------


def gate_tools() -> dict[str, bool]:
    py = sys.executable
    bin_dir = Path(py).parent
    steps = {
        "ruff": [py, "-m", "ruff", "check", "src", "tests", "scripts"],
        "format": [py, "-m", "ruff", "format", "--check", "src", "tests", "scripts"],
        "mypy": [py, "-m", "mypy"],
        "import-linter": [str(bin_dir / "lint-imports")],
    }
    return {
        name: run(cmd, {"PYTHONPATH": str(ROOT / "src")}).returncode == 0
        for name, cmd in steps.items()
    }


def test_pass(complet: bool) -> tuple[dict[str, dict[str, Any]], bool, float | None]:
    """Une passe pytest : relevés du greffon recoupés par JUnit, garde, couverture."""
    tmp = Path(tempfile.mkdtemp(prefix="grille-"))
    out, junit, cov = tmp / "records.json", tmp / "junit.xml", tmp / "cov.json"
    marks = "" if complet else "not llm"
    has_cov = run([sys.executable, "-c", "import pytest_cov"]).returncode == 0
    cmd = [sys.executable, "-m", "pytest", "-p", "grille", "-q", "-p", "no:cacheprovider",
           f"--junitxml={junit}", "-m", marks, "tests"]  # fmt: skip
    if has_cov:
        cmd += ["--cov=invoice_ai", f"--cov-report=json:{cov}", "--cov-fail-under=0"]
    pythonpath = os.pathsep.join([str(ROOT / "scripts"), str(ROOT / "src")])
    proc = run(cmd, {"GRILLE_OUT": str(out), "PYTHONPATH": pythonpath})
    if proc.returncode not in (0, 1) or not out.exists() or not junit.exists():
        tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-20:])
        raise SystemExit(f"pytest n'a pas pu tourner (code {proc.returncode}) :\n{tail}")
    records: dict[str, dict[str, Any]] = json.loads(out.read_text(encoding="utf-8"))
    junit_ok = set()
    for case in ET.parse(junit).getroot().iter("testcase"):
        if not any(child.tag in ("failure", "error", "skipped") for child in case):
            file = (case.get("classname") or "").replace(".", "/")
            junit_ok.add(f"{file}.py::{case.get('name')}")
    for nodeid, rec in records.items():
        if rec["outcome"] == "passed" and nodeid not in junit_ok:
            rec["outcome"] = "désaccord JUnit"
    coverage = None
    if has_cov and cov.exists():
        coverage = float(json.loads(cov.read_text(encoding="utf-8"))["totals"]["percent_covered"])
    shutil.rmtree(tmp, ignore_errors=True)
    return records, proc.returncode == 0, coverage


# --- Mesures (complet) --------------------------------------------------------------------------


def draw_seed(sha: str) -> int:
    path = STATE / "GRAINES.md"
    text = path.read_text(encoding="utf-8") if path.exists() else "# Graines\n\n"
    used = {int(x) for x in re.findall(r"^- (\d+) ", text, re.M)}
    seed = secrets.randbelow(10**6)
    while seed in used:
        seed = secrets.randbelow(10**6)
    path.write_text(
        text + f"- {seed} : {datetime.now(UTC).date()} commit {sha} — mesure grille.py\n", "utf-8"
    )
    return seed


def measure_eval(sha: str) -> dict[str, Any]:
    """Génère un lot neuf, lance l'évaluation, recalcule B2 et B3 depuis les vérités."""
    for script in ("scripts/lot_grille.py",):
        if not (ROOT / script).exists():
            return {"erreur": f"{script} absent (à créer)"}
    seed = draw_seed(sha)
    lot = ROOT / "data" / f"eval-{seed}"
    mesure = STATE / "mesures" / f"{sha}-{seed}"
    mesure.mkdir(parents=True, exist_ok=True)
    gen = run([sys.executable, "scripts/lot_grille.py", "--seed", str(seed), "--n", str(LOT_SIZE),
               "--out", str(lot)])  # fmt: skip
    if gen.returncode != 0:
        return {
            "graine": seed,
            "erreur": "génération du lot en échec",
            "sortie": gen.stderr[-2000:],
        }
    eval_json = mesure / "eval.json"
    exe = Path(sys.executable).parent / "invoice-ai"
    ev = run([str(exe), "eval", str(lot), "--json", str(eval_json),
              "--out", str(mesure / "eval.md")])  # fmt: skip
    (mesure / "eval.log").write_text(ev.stdout + ev.stderr, encoding="utf-8")
    if ev.returncode != 0 or not eval_json.exists():
        return {"graine": seed, "erreur": f"invoice-ai eval en échec (code {ev.returncode})"}
    sys.path.insert(0, str(ROOT / "src"))
    from invoice_ai.evaluation import SILENT_FIELDS

    cases = json.loads(eval_json.read_text(encoding="utf-8"))["cases"]
    truths = {p.name.removesuffix(".truth.json"): p for p in lot.glob("*.truth.json")}
    names = [c["name"] for c in cases]
    if len(names) != len(set(names)) or set(names) != set(truths) or len(names) != LOT_SIZE:
        return {"graine": seed, "erreur": "documents évalués différents du lot généré"}
    comp = dict.fromkeys(QUOTAS, 0)
    types_seen: set[str] = set()
    approved = silent = planted_docs = caught_docs = clean = clean_review = 0
    fields_ok = fields_total = 0
    for c in cases:
        t = json.loads(truths[c["name"]].read_text(encoding="utf-8"))
        comp["scan"] += bool(t.get("scan"))
        comp["ood"] += t.get("ood_seed") == seed
        comp["multi_taux"] += len({x.get("rate") for x in t.get("tax_breakdown") or []}) > 1
        comp["avoir_acompte"] += t.get("document_type") in PARTIAL_DOCS
        checked: dict[str, bool] = c["checked"]
        failed = c["status"] == "failed"
        fields_total += max(len(checked), 1)
        fields_ok += 0 if failed else sum(checked.values())
        anomalies = t.get("anomalies") or []
        types_seen |= set(anomalies)
        if c["status"] == "approved":
            approved += 1
            silent += bool(anomalies or any(not checked.get(f, False) for f in SILENT_FIELDS))
        if anomalies:
            planted_docs += 1
            expected = set(t.get("expected_issues") or [])
            if (
                c["status"] == "needs_review"
                and expected
                and expected <= set(c.get("issues") or [])
            ):
                caught_docs += 1
        else:
            clean += 1
            clean_review += c["status"] != "approved"  # un échec compte comme une révision
    return {
        "graine": seed, "documents": len(cases), "composition": comp,
        "composition_ok": all(comp[k] >= q * len(cases) for k, q in QUOTAS.items()),
        "approuvees": approved, "erreurs_silencieuses": silent,
        "borne_haute_silencieuses": upper_bound(silent, approved),
        "exactitude": fields_ok / fields_total if fields_total else 0.0,
        "propres_en_revision": clean_review / clean if clean else 1.0,
        "documents_anomalie": planted_docs, "documents_attrapes": caught_docs,
        "rappel": caught_docs / planted_docs if planted_docs else 0.0,
        "borne_basse_rappel": lower_bound(caught_docs, planted_docs),
        "types_b3_manquants": sorted(B3_TYPES - types_seen),
    }  # fmt: skip


def measure_json(script: str) -> dict[str, Any]:
    if not (ROOT / script).exists():
        return {"erreur": f"{script} absent (à créer)"}
    proc = run([sys.executable, script, "--json"], {"PYTHONPATH": str(ROOT / "src")})
    try:
        data = dict(json.loads(proc.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError):
        return {"erreur": f"{script} : sortie illisible (code {proc.returncode})"}
    data["code"] = proc.returncode
    return data


# --- Contrôles statiques ------------------------------------------------------------------------


def coverage_escapes() -> list[str]:
    hits = []
    for base in ("src", "tests", "scripts"):
        for f in (ROOT / base).rglob("*.py"):
            if f.name != "grille.py" and re.search(r"(?i)no\s*cover", f.read_text("utf-8")):
                hits.append(f.relative_to(ROOT).as_posix())
    if re.search(r"^\[tool\.coverage", (ROOT / "pyproject.toml").read_text("utf-8"), re.M):
        hits.append("pyproject.toml: [tool.coverage]")
    hits += [n for n in (".coveragerc", "setup.cfg", "tox.ini") if (ROOT / n).exists()]
    return hits


def actions_pinned(text: str) -> bool:
    uses = [u.strip("'\"") for u in re.findall(r"uses:\s*([^\s#]+)", text)]
    remote = [u for u in uses if not u.startswith("./")]
    return bool(remote) and all(re.search(r"@[0-9a-f]{40}$", u) for u in remote)


def lock_file() -> Path | None:
    for name in ("requirements.lock", "uv.lock", "pylock.toml"):
        path = ROOT / name
        if path.exists() and "sha256" in path.read_text(encoding="utf-8"):
            return path
    return None


def public_routes_declared(records: dict[str, dict[str, Any]]) -> set[tuple[str, str]] | None:
    """Liste blanche déclarée dans le fichier du test d'inventaire (C1)."""
    for nodeid, rec in records.items():
        if ["C1", "inventaire_routes"] in [list(m) for m in rec["marks"]]:
            text = (ROOT / nodeid.split("::")[0]).read_text(encoding="utf-8")
            m = re.search(r"PUBLIC_ROUTES\s*=\s*(\{[^}]*\})", text)
            if m:
                try:
                    return {tuple(x) for x in ast.literal_eval(m.group(1))}
                except (ValueError, SyntaxError):
                    return None
    return None


# --- Notation -----------------------------------------------------------------------------------


def grade(complet: bool, brouillon: bool) -> dict[str, Any]:
    sha = git("rev-parse", "HEAD")
    tools = gate_tools()
    records, tests_green, coverage = test_pass(complet)

    by_case: dict[tuple[str, str], list[str]] = {}
    unknown = []
    for nodeid, rec in records.items():
        if rec.get("inherited"):
            unknown.append(f"{nodeid} : marqueur grille hérité (module ou classe), ignoré")
        if len(rec["marks"]) > 1:
            unknown.append(f"{nodeid} : plusieurs marqueurs grille, ignoré")
            continue
        for mark in rec["marks"]:
            crit, case = [*list(mark), "", ""][:2]
            if crit not in CASES or case not in CASES[crit]:
                unknown.append(f"{nodeid} : {mark} inconnu")
            elif (crit, case) in LLM_CASES and not rec.get("llm"):
                unknown.append(f"{nodeid} : {mark} exige aussi le marqueur llm")
            else:
                by_case.setdefault((crit, case), []).append(rec["outcome"])

    def case_ok(crit: str, case: str) -> bool:
        outcomes = by_case.get((crit, case), [])
        return bool(outcomes) and all(o == "passed" for o in outcomes)

    def conserved_ok(crit: str) -> bool:
        for spec in CONSERVED.get(crit, ()):
            hits = [
                r for n, r in records.items()
                if n == spec or n.startswith((spec + "::", spec + "["))
            ]  # fmt: skip
            if not hits or any(r["outcome"] != "passed" for r in hits):
                return False
        return True

    ci, jobs = ci_status(sha)
    wf = workflows_text()
    eval_m: dict[str, Any] = measure_eval(sha) if complet else {"erreur": "mode rapide"}
    result: dict[str, float] = {}
    proofs: dict[str, dict[str, Any]] = {}
    for crit in POINTS:
        cases = CASES.get(crit, ())
        got = {c for c in cases if case_ok(crit, c)}
        cons = conserved_ok(crit)
        p: dict[str, Any] = {"cas_reussis": sorted(got), "cas_manquants": sorted(set(cases) - got)}
        if crit in CONSERVED:
            p["conserves"] = cons
        full = bool(cases) and got == set(cases) and cons
        half = bool(cases) and bool(got) and len(got) * 2 >= len(cases) and cons
        if crit == "A1":
            readme = ROOT / "tests" / "fixtures" / "README.md"
            p["licence_exemples"] = (
                readme.exists() and "licence" in readme.read_text("utf-8").lower()
            )
            full = full and p["licence_exemples"]
            half = got >= set(cases) - {"exemples_officiels"} and cons
        if crit in DOCS:
            p["documents_manquants"] = [d for d in DOCS[crit] if not (ROOT / d).exists()]
            full = full and not p["documents_manquants"]
        if crit in ("B2", "B3"):
            m = eval_m
            p["mesure"] = m
            ok = "erreur" not in m and m["composition_ok"]
            if crit == "B2":
                silent_ok = ok and m["approuvees"] >= 60 and m["erreurs_silencieuses"] == 0
                silent_ok = silent_ok and m["borne_haute_silencieuses"] <= 0.05
                full = silent_ok and m["exactitude"] >= 0.95 and m["propres_en_revision"] <= 0.30
                half = silent_ok
            else:
                many = ok and m["documents_anomalie"] >= 30 and not m["types_b3_manquants"]
                full = many and m["rappel"] >= 0.90 and m["borne_basse_rappel"] >= 0.80 and cons
                half = many and m["rappel"] >= 0.80 and cons
        if crit == "B5":
            m = measure_json("scripts/debit.py") if complet else {"erreur": "mode rapide"}
            p["mesure"] = m
            per_hour = m.get("per_hour", {})
            met = [k for k, f in DEBIT_FLOORS.items() if float(per_hour.get(k, 0)) >= f]
            full, half = len(met) == len(DEBIT_FLOORS), len(met) >= 2
        if crit == "C1":
            p["liste_blanche_conforme"] = public_routes_declared(records) == PUBLIC_ROUTES
            full, half = full and p["liste_blanche_conforme"], half and p["liste_blanche_conforme"]
        if crit == "C5":
            lock = lock_file()
            p["verrou_dependances"] = lock is not None
            p["actions_epinglees"] = actions_pinned(wf)
            p["job_image"] = job_ok(jobs, "image") and "USER" in wf + _dockerfile()
            if complet and lock is not None:
                audit = run([sys.executable, "-m", "pip_audit", "-r", str(lock), "--strict"])
                p["pip_audit"] = audit.returncode == 0
            extras = [p["verrou_dependances"], p["actions_epinglees"], p["job_image"],
                      bool(p.get("pip_audit"))]  # fmt: skip
            full = full and all(extras)
            half = bool(got) and sum(extras) >= 2
        if crit == "D1":
            compose = job_ok(jobs, "compose") and "docker compose" in wf and "/health" in wf
            p["job_compose"] = compose
            full, half = full and compose, bool(got) and compose
        if crit == "E1":
            full = half = True  # le juge tranche (règle 8)
        if crit == "E3":
            escapes = coverage_escapes()
            p["couverture"] = coverage
            p["echappatoires_couverture"] = escapes
            cov_ok = coverage is not None and coverage >= COVERAGE_MIN and not escapes
            mut_ok = False
            if complet:
                mut = measure_json("scripts/mutate.py")
                mods = [str(x).replace("\\", "/") for x in mut.get("modules", [])]
                covered = all(any(x in m for m in mods) for x in MUTATE_MODULES)
                rate = mut["killed"] / mut["total"] if mut.get("total") else 0.0
                p["mutation"] = {"modules": mods, "taux_tues": rate, "erreur": mut.get("erreur")}
                mut_ok = mut.get("code") == 0 and covered and rate >= 0.85
            full, half = cov_ok and mut_ok, cov_ok or mut_ok
        p["statut"] = "plein" if full else ("moitie" if half else "zero")
        if crit in JUDGE_READS:
            p["attend_le_juge"] = True
        proofs[crit] = p
        result[crit] = float(POINTS[crit]) if full else (POINTS[crit] / 2 if half else 0.0)

    clean_tree = git("status", "--porcelain", "--untracked-files=no") == ""
    on_main = sha == git("rev-parse", "origin/main")
    gate = {**tools, "pytest": tests_green, "ci": ci, "ci_jobs": jobs,
            "arbre_propre": clean_tree, "head_egal_origin_main": on_main}  # fmt: skip
    regression = not all(tools.values()) or not tests_green or ci != "vert"
    valid = clean_tree and on_main and not brouillon
    return {
        "commit": sha, "mode": "complet" if complet else "rapide", "valide": valid,
        "garde": gate, "regression": regression,
        "note_code_script": 0.0 if regression else sum(result.values()),
        "par_critere": result, "preuves": proofs, "marqueurs_inconnus": unknown,
    }  # fmt: skip


def _dockerfile() -> str:
    path = ROOT / "Dockerfile"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def main() -> int:
    if "--figer" in sys.argv:
        write_fingerprints()
        print(SHA_FILE.read_text(encoding="utf-8"))
        return 0
    frozen = check_frozen()
    if frozen:
        print("pas de note :", *frozen, sep="\n  ")
        return 3
    brouillon = "--brouillon" in sys.argv
    points = grade(complet="--rapide" not in sys.argv, brouillon=brouillon)
    if not points["valide"] and not brouillon:
        print("pas de note : arbre non propre ou HEAD différent d'origin/main (--brouillon ?)")
        return 3
    preuves = {
        "commit": points["commit"],
        "garde": {k: v for k, v in points["garde"].items() if k != "ci_jobs"},
        "preuves": {c: {k: v for k, v in d.items() if k != "statut"} for c, d in points["preuves"].items()},
        "marqueurs_inconnus": points["marqueurs_inconnus"],
    }  # fmt: skip
    reports = ROOT / "reports"
    reports.mkdir(exist_ok=True)
    for name, data in (("grille.json", points), ("grille-preuves.json", preuves)):
        (reports / name).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
        )
    for crit, pts in points["par_critere"].items():
        print(f"{crit:3} {pts:4.1f} / {POINTS[crit]:<2} {points['preuves'][crit]['statut']}")
    print("garde :", {k: v for k, v in points["garde"].items() if k != "ci_jobs"})
    for line in points["marqueurs_inconnus"]:
        print("marqueur ignoré :", line)
    label = "brouillon" if brouillon else points["mode"]
    print(f"note code (script, {label}) : {points['note_code_script']:.1f} / 100")
    return 1 if points["regression"] else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
