"""Circuit de validation et fournisseurs (GRILLE.md, A5) : rejet motivé, seuils d'approbation
par montant, table des fournisseurs (SIREN ou n° de TVA) et import de leurs IBAN, contrôle du
destinataire, rapprochement avec les bons de commande. Tout passe par HTTP ou par la CLI."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stdnum.fr import siren as fr_siren

from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.cli import build_parser, main
from invoice_ai.domain.circuit import Company
from invoice_ai.domain.document import OcrDocument, OcrPage
from invoice_ai.domain.models import Invoice, Party, RawInvoice
from invoice_ai.domain.rules import RuleContext, validate
from invoice_ai.ocr.loader import load_document_with_images
from invoice_ai.storage.db import MIGRATIONS, SCHEMA, DocumentLocked, Store
from invoice_ai.worker import Worker
from tests.einvoice_samples import DEFAULT, Sample, cii_xml
from tests.test_api import PASSWORD, REF, FixedExtractor, login


def siren(prefix: str) -> str:
    """SIREN valide (clé de Luhn) qui commence par ces 8 chiffres."""
    return next(prefix + d for d in "0123456789" if fr_siren.is_valid(prefix + d))


def fr_vat(number: str) -> str:
    return f"FR{(12 + 3 * (int(number) % 97)) % 97:02d}{number}"


def fr_iban(bban: str) -> str:
    """IBAN français valide pour 23 chiffres de BBAN."""
    return f"FR{98 - int(bban + '152700') % 97:02d}{bban}"


COMPANY = siren("73282932")
OTHER_CUSTOMER = siren("55210055")
KNOWN = DEFAULT  # Blanchet SAS, FR40303265045, IBAN connu (facture approuvée en base)
NEW_VENDOR = DEFAULT.but(vendor="Dupont Fournitures", vendor_vat=fr_vat(siren("44306184")))
IBAN_F = fr_iban("30004000031234567890143")
IBAN_G = fr_iban("30004000039876543210143")


def cii(
    s: Sample,
    *,
    customer_siren: str | None = None,
    customer_vat: str | None = None,
    vendor_siren: str | None = None,
    order: str | None = None,
) -> bytes:
    """CII du générateur de test, avec identifiants du client et du fournisseur, et n° de
    commande, insérés à leur place dans le schéma."""
    xml = cii_xml(s).decode()
    seller, buyer = f"<ram:Name>{s.vendor}</ram:Name>", f"<ram:Name>{s.customer}</ram:Name>"
    legal = '<ram:SpecifiedLegalOrganization><ram:ID schemeID="0002">{}</ram:ID>'
    legal += "</ram:SpecifiedLegalOrganization>"
    if vendor_siren:
        xml = xml.replace(seller, seller + legal.format(vendor_siren), 1)
    if customer_siren:
        xml = xml.replace(buyer, buyer + legal.format(customer_siren), 1)
    if customer_vat:
        tax = f'<ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">{customer_vat}</ram:ID>'
        tax += "</ram:SpecifiedTaxRegistration>"
        xml = xml.replace(
            "<ram:CountryID>FR</ram:CountryID></ram:PostalTradeAddress>\n      </ram:BuyerTradeParty>",
            "<ram:CountryID>FR</ram:CountryID></ram:PostalTradeAddress>"
            f"{tax}\n      </ram:BuyerTradeParty>",
            1,
        )
    if order:
        ref = "<ram:BuyerOrderReferencedDocument><ram:IssuerAssignedID>"
        ref += f"{order}</ram:IssuerAssignedID></ram:BuyerOrderReferencedDocument>"
        xml = xml.replace("</ram:BuyerTradeParty>", "</ram:BuyerTradeParty>" + ref, 1)
    return xml.encode()


@dataclass
class Env:
    store: Store
    worker: Worker
    client: TestClient
    data: Path
    uploads: int = 0

    def upload(self, s: Sample, **ids: str) -> dict[str, Any]:
        """Dépose la facture en CII, datée 21 jours avant la précédente : deux factures du même
        fournisseur au même total ne passent pas pour un doublon probable."""
        self.uploads += 1
        issued = REF - timedelta(days=21 * self.uploads)
        s = s.but(
            issue=issued.strftime("%Y%m%d"),
            due=(issued + timedelta(days=30)).strftime("%Y%m%d"),
        )
        xml = cii(s, **ids)
        response = self.client.post("/api/documents", files=[("files", ("f.xml", xml))])
        assert response.status_code == 201, response.text
        assert self.worker.process_one()
        return self.doc(response.json()[0]["id"])

    def doc(self, doc_id: int) -> dict[str, Any]:
        detail: dict[str, Any] = self.client.get(f"/api/documents/{doc_id}").json()
        return detail

    def codes(self, doc: dict[str, Any]) -> set[str]:
        return {i["code"] for i in doc["issues"]}


def seed_approved(store: Store, files: Path, vendor: Party, n: int = 1) -> None:
    old = files / f"ancienne-{n}.pdf"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"%PDF-1 ancienne " + str(n).encode())
    row, _ = store.add_document(old, files)
    store.save_result(
        row.id,
        status="approved",
        raw=RawInvoice(invoice_number=f"ANCIENNE-{n}"),
        invoice=Invoice(
            invoice_number=f"ANCIENNE-{n}",
            invoice_date=REF - timedelta(days=300),
            vendor=vendor,
            total=Decimal("1.00"),
        ),
        issues=[],
        evidence={},
        confidence={},
        document=OcrDocument("ancienne", "text_layer", (OcrPage(1, 600, 800, ()),)),
        timings={},
        model="fake",
    )


def make_env(tmp_path: Path) -> Env:
    data = tmp_path / "app"
    store = Store(data / "invoice-ai.sqlite3")
    worker = Worker(
        store=store,
        loader=load_document_with_images,
        extractor=FixedExtractor(RawInvoice()),
        model="fake",
        today=lambda: REF,
    )
    config = AppConfig(
        store=store,
        files_dir=data / "files",
        worker=worker,
        background_workers=0,
        today=lambda: REF,
        allowed_hosts=("testserver",),
    )
    seed_approved(
        store, tmp_path / "seed", Party(name=KNOWN.vendor, vat_id=KNOWN.vendor_vat, iban=KNOWN.iban)
    )
    store.add_user("alice", PASSWORD, "approver")
    store.add_user("bob", PASSWORD, "reviewer")
    store.add_user("carol", PASSWORD, "approver")
    client = TestClient(create_app(config))
    login(client, "alice")
    return Env(store, worker, client, data)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


def test_the_known_vendor_sample_is_approved_without_any_setting(env: Env) -> None:
    doc = env.upload(KNOWN, customer_siren=OTHER_CUSTOMER)
    assert doc["status"] == "approved", doc["issues"]


# --- Rejet -----------------------------------------------------------------------------------


@pytest.mark.grille("A5", "statut_rejetee")
def test_rejection_needs_a_reason_and_an_approver_and_locks_the_invoice(env: Env) -> None:
    client = env.client
    doc = env.upload(NEW_VENDOR.but(number="R-1", iban=IBAN_F))
    assert doc["status"] == "needs_review"
    url = f"/api/documents/{doc['id']}/reject"

    login(client, "bob")
    assert client.post(url, json={"reason": "fausse facture"}).status_code == 403
    login(client, "alice")
    for body in ({}, {"reason": ""}, {"reason": "   "}, {"reason": 12}, {"reason": "x" * 5000}):
        assert client.post(url, json=body).status_code == 422, body
    assert (
        client.post(
            url, content=b"\xff\xfe", headers={"content-type": "application/json"}
        ).status_code
        == 422
    )
    assert env.doc(doc["id"])["status"] == "needs_review"

    done = client.post(url, json={"reason": "  fournisseur inconnu, jamais commandé  "})
    assert done.status_code == 200, done.text
    rejected = done.json()
    assert rejected["status"] == "rejected"
    assert rejected["rejection_reason"] == "fournisseur inconnu, jamais commandé"
    assert rejected["reviewed_by"] == "alice"
    last = rejected["events"][-1]
    assert last["action"] == "rejected" and "alice" in last["detail"]
    assert "fournisseur inconnu" in last["detail"]

    # Verrouillée : ni correction, ni approbation, ni second rejet, ni export.
    review = f"/api/documents/{doc['id']}/review"
    assert client.post(review, json={"values": {}, "override_reason": "x"}).status_code == 409
    assert client.post(review, json={"values": {}, "approve": False}).status_code == 409
    assert client.post(url, json={"reason": "encore"}).status_code == 409
    assert doc["id"] not in {i for i, _ in env.store.exportable(again=True)}
    with pytest.raises(DocumentLocked):
        env.store.record_export([doc["id"]], "csv")
    assert env.store.verify_audit_log().ok

    # Une facture approuvée ne se rejette pas.
    approved = env.upload(KNOWN.but(number="R-2"))
    assert approved["status"] == "approved"
    refused = client.post(f"/api/documents/{approved['id']}/reject", json={"reason": "erreur"})
    assert refused.status_code == 409
    assert env.doc(approved["id"])["status"] == "approved"
    assert client.post("/api/documents/9999/reject", json={"reason": "x"}).status_code == 404

    # Formulaire de la page : motif vide refusé avec un message, motif donné accepté.
    other = env.upload(NEW_VENDOR.but(number="R-3", iban=IBAN_F))
    form = f"/documents/{other['id']}/reject"
    empty = client.post(form, data={"reason": " "}, follow_redirects=False)
    assert empty.status_code == 303 and "error=" in empty.headers["location"]
    assert env.doc(other["id"])["status"] == "needs_review"
    login(client, "bob")
    by_reviewer = client.post(form, data={"reason": "doublon"}, follow_redirects=False)
    assert by_reviewer.status_code == 303 and "error=" in by_reviewer.headers["location"]
    login(client, "alice")
    ok = client.post(form, data={"reason": "doublon papier"}, follow_redirects=False)
    assert ok.status_code == 303 and "error" not in ok.headers["location"]
    assert env.doc(other["id"])["status"] == "rejected"
    page = client.get(f"/documents/{other['id']}")
    assert "doublon papier" in page.text and "Valider et approuver" not in page.text
    assert client.get("/api/stats").json().get("rejected") == 2


def test_migration_keeps_documents_and_allows_the_rejected_status(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.execute(
        "INSERT INTO documents (filename, path, sha256, status, created_at, updated_at)"
        " VALUES ('a.pdf', 'x', 'h', 'needs_review', 't', 't')"
    )
    db.execute(
        "INSERT INTO events (document_id, action, detail, at) VALUES (1, 'queued', 'a', 't')"
    )
    db.commit()
    db.close()
    store = Store(path)
    assert store.schema_version == len(MIGRATIONS)
    assert [(r.filename, r.status) for r in store.documents()] == [("a.pdf", "needs_review")]
    with store.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    store.reject(1, "alice", "hors périmètre")
    assert store.get(1) is not None and store.get(1).status == "rejected"  # type: ignore[union-attr]
    with pytest.raises(DocumentLocked):
        store.reject(1, "alice", "encore")
    assert store.verify_audit_log().ok


# --- Seuils d'approbation --------------------------------------------------------------------


@pytest.mark.grille("A5", "seuils_multi_niveaux")
def test_amount_levels_ask_one_then_two_distinct_approvers(env: Env) -> None:
    client = env.client
    env.worker.auto_approve_max = Decimal(1000)
    env.worker.approval_levels = ((Decimal(5000), 2),)

    small = env.upload(KNOWN.but(number="S-1", unit_price=Decimal("250.00")))
    assert small["status"] == "approved", small["issues"]

    middle = env.upload(KNOWN.but(number="S-2"))  # 1 200 TTC : un approbateur
    assert middle["status"] == "needs_review" and middle["approvals_needed"] == 1
    url = f"/api/documents/{middle['id']}/review"
    assert client.post(url, json={"values": {}}).json()["status"] == "approved"

    big = env.upload(KNOWN.but(number="S-3", unit_price=Decimal("2500.00")))  # 6 000 TTC
    assert big["status"] == "needs_review", big["issues"]
    assert big["approvals_needed"] == 2 and "seuil:2" in big["flags"]
    url = f"/api/documents/{big['id']}/review"
    first = client.post(url, json={"values": {}}).json()
    assert first["status"] == "needs_review" and first["approvals"] == ["alice"]
    again = client.post(url, json={"values": {}}).json()
    assert again["status"] == "needs_review", "la même personne ne compte qu'une fois"
    login(client, "bob")
    assert client.post(url, json={"values": {}}).status_code == 403
    login(client, "carol")
    assert client.post(url, json={"values": {}}).json()["status"] == "approved"

    # Le niveau reste acquis : baisser le total à la main ne retire pas la seconde approbation.
    login(client, "alice")
    lowered = env.upload(KNOWN.but(number="S-4", unit_price=Decimal("2500.00")))
    url = f"/api/documents/{lowered['id']}/review"
    values = {"total": "600.00", "subtotal": "500.00", "tax_amount": "100.00"}
    after = client.post(url, json={"values": values, "override_reason": "lu faux"}).json()
    assert after["status"] == "needs_review" and after["approvals_needed"] == 2

    # Un niveau sans plafond d'approbation automatique empêche quand même l'approbation seule.
    env.worker.auto_approve_max = None
    env.worker.approval_levels = ((Decimal(5000), 2), (Decimal(50000), 3))
    alone = env.upload(KNOWN.but(number="S-5", unit_price=Decimal("2600.00")))
    assert alone["status"] == "needs_review" and alone["approvals_needed"] == 2
    huge = env.upload(KNOWN.but(number="S-6", unit_price=Decimal("25000.00")))
    assert huge["approvals_needed"] == 3


@pytest.mark.parametrize(
    "text",
    [
        "",
        "abc",
        "5000",
        "nan:2",
        "inf:2",
        "1e400:2",
        "-5:2",
        "5000:0",
        "5000:9",
        "5000:٢",
        "٥٠٠٠:2",
        "5000:2,1000:3",
        "5000:2,9000:2",
    ],
)
def test_bad_approval_levels_are_refused_by_the_cli(text: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["serve", "--approval-levels", text])


def test_approval_levels_are_parsed_by_the_cli() -> None:
    args = build_parser().parse_args(["serve", "--approval-levels", "5000:2, 20 000.50:3"])
    assert args.approval_levels == ((Decimal(5000), 2), (Decimal("20000.50"), 3))


# --- Destinataire ----------------------------------------------------------------------------


@pytest.mark.grille("A5", "destinataire")
def test_invoice_must_be_addressed_to_the_configured_company(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    data = ["--data", str(env.data)]
    # Sans réglage : aucun signal nouveau, même adressée à une autre entreprise.
    before = env.upload(KNOWN.but(number="D-0"), customer_siren=OTHER_CUSTOMER)
    assert before["status"] == "approved"

    for bad in (["--siren", "732829321"], ["--siren", "٧٣٢٨٢٩٣٢٠"], ["--vat", "FR00732829320"], []):
        assert main(["company", "set", *bad, *data]) == 1, bad
        assert "refusé" in capsys.readouterr().err
    assert env.store.company() is None
    assert main(["company", "set", "--siren", COMPANY, "--name", "Acme France", *data]) == 0
    assert main(["company", "show", *data]) == 0
    assert COMPANY in capsys.readouterr().out

    mine = env.upload(KNOWN.but(number="D-1"), customer_siren=COMPANY)
    assert mine["status"] == "approved", mine["issues"]
    by_vat = env.upload(KNOWN.but(number="D-2"), customer_vat=fr_vat(COMPANY))
    assert by_vat["status"] == "approved", by_vat["issues"]

    other = env.upload(KNOWN.but(number="D-3"), customer_siren=OTHER_CUSTOMER)
    assert other["status"] == "needs_review" and "wrong_customer" in env.codes(other)
    wrong = next(i for i in other["issues"] if i["code"] == "wrong_customer")
    assert wrong["severity"] == "error"
    other_vat = env.upload(KNOWN.but(number="D-4"), customer_vat=fr_vat(OTHER_CUSTOMER))
    assert "wrong_customer" in env.codes(other_vat)
    named = env.upload(KNOWN.but(number="D-5", customer="Société Tierce"))
    assert named["status"] == "needs_review" and "customer_name_mismatch" in env.codes(named)

    # Fournisseur et client intervertis : la facture semble émise par l'entreprise elle-même.
    swapped = env.upload(KNOWN.but(number="D-6"), vendor_siren=COMPANY)
    assert swapped["status"] == "needs_review" and "vendor_is_company" in env.codes(swapped)
    same_name = env.upload(KNOWN.but(number="D-7", vendor="ACME  france"))
    assert "vendor_is_company" in env.codes(same_name)

    # Corriger le SIREN du client relance le contrôle.
    url = f"/api/documents/{other['id']}/review"
    fixed = env.client.post(url, json={"values": {"customer.siren": COMPANY}}).json()
    assert "wrong_customer" not in env.codes(fixed)

    assert main(["company", "clear", *data]) == 0
    after = env.upload(KNOWN.but(number="D-8"), customer_siren=OTHER_CUSTOMER)
    assert after["status"] == "approved"


def test_company_can_come_from_the_environment(env: Env) -> None:
    from invoice_ai.cli import company_from_env

    assert company_from_env({}) is None
    company = company_from_env({"INVOICE_AI_COMPANY_VAT": fr_vat(COMPANY)})
    assert company is not None and company.siren == COMPANY
    with pytest.raises(ValueError, match="SIREN"):
        company_from_env({"INVOICE_AI_COMPANY_SIREN": "123"})
    env.worker.company = company
    other = env.upload(KNOWN.but(number="E-1"), customer_siren=OTHER_CUSTOMER)
    assert "wrong_customer" in env.codes(other)


# --- Table et import des fournisseurs ----------------------------------------------------------

DUPONT = siren("44306184")


def import_vendors(client: TestClient, content: bytes | str) -> Any:
    body = content.encode() if isinstance(content, str) else content
    return client.post("/api/vendors/import", files=[("file", ("fournisseurs.csv", body))])


@pytest.mark.grille("A5", "table_fournisseurs_ids")
def test_vendor_table_identifies_vendors_by_siren_or_vat(env: Env) -> None:
    client = env.client
    content = (
        "nom;siren;tva;iban\n"
        f"Blanchet SAS;;FR40303265045;{IBAN_F}\n"
        f"Blanchet SAS;303265045;;{IBAN_G}\n"
        f"Dupont Fournitures;{DUPONT};;\n"
    )
    response = import_vendors(client, content)
    assert response.status_code == 200, response.text
    assert response.json() == {"vendors": 2, "ibans": 2}
    vendors = {v["name"]: v for v in client.get("/api/vendors").json()}
    assert set(vendors) == {"Blanchet SAS", "Dupont Fournitures"}
    blanchet = vendors["Blanchet SAS"]
    assert blanchet["siren"] == "303265045" and blanchet["vat_id"] == "FR40303265045"
    assert sorted(i["iban"] for i in blanchet["ibans"]) == sorted([IBAN_F, IBAN_G])
    assert all(i["imported_by"] == "alice" for i in blanchet["ibans"])
    assert vendors["Dupont Fournitures"]["siren"] == DUPONT

    # Réimporter le même fichier ne crée rien.
    assert import_vendors(client, content).json() == {"vendors": 0, "ibans": 0}
    assert len(client.get("/api/vendors").json()) == 2

    refused = {
        "ni SIREN ni TVA": f"nom;siren;tva;iban\nSans Id;;;{IBAN_F}\n",
        "TVA française d'un autre SIREN (Blanchet)": f"nom;siren;tva;iban\nMélange;{DUPONT};FR40303265045;\n",
        "TVA d'un autre SIREN": f"nom;siren;tva;iban\nX;{DUPONT};{fr_vat(COMPANY)};\n",
    }
    for label, bad in refused.items():
        response = import_vendors(client, bad)
        assert response.status_code == 422, label
        assert "ligne 2" in response.json()["detail"], label
    assert len(client.get("/api/vendors").json()) == 2
    login(client, "bob")
    assert client.get("/api/vendors").status_code == 200
    page = client.get("/vendors")
    assert page.status_code == 200 and "Dupont Fournitures" in page.text


@pytest.mark.grille("A5", "import_fournisseurs")
def test_imported_ibans_are_known_without_laundering_invoices_already_received(
    env: Env,
) -> None:
    client = env.client
    vendor = NEW_VENDOR.vendor_vat
    good = f"nom;siren;tva;iban\nDupont Fournitures;;{vendor};{IBAN_F}\n"

    login(client, "bob")
    assert import_vendors(client, good).status_code == 403
    login(client, "alice")
    bad_files: dict[str, bytes | str] = {
        "encodage": b"nom;siren;tva;iban\n\x81\x8d\x8f\x90;;FR40303265045;\n",
        "vide": b"",
        "colonne iban absente": f"nom;siren;tva\nX;{DUPONT};\n",
        "sans identifiant": f"nom;iban\nX;{IBAN_F}\n",
        "clé IBAN fausse": f"nom;siren;tva;iban\nX;{DUPONT};;{IBAN_F[:-1]}0\n",
        "clé SIREN fausse": f"nom;siren;tva;iban\nX;{DUPONT[:-1]}0;;\n",
        "chiffres arabes": "nom;siren;tva;iban\nX;٤٤٣٠٦١٨٤٢;;\n",
        "chiffres pleine largeur": "nom;siren;tva;iban\nX;４４３０６１８４２;;\n",
        "TVA fausse": "nom;siren;tva;iban\nX;;FR00303265045;\n",
        "ligne trop courte": f"nom;siren;tva;iban\nX;{DUPONT}\n",
    }
    for label, content in bad_files.items():
        response = import_vendors(client, content)
        assert response.status_code == 422, (label, response.text)
        assert response.json()["detail"], label
    too_big = import_vendors(client, b"nom;siren;tva;iban\n" + b"x" * (3 * 1024 * 1024))
    assert too_big.status_code == 413
    assert client.get("/api/vendors").json() == []

    # Facture reçue avant l'import, à un IBAN encore inconnu.
    before = env.upload(NEW_VENDOR.but(number="I-1", iban=IBAN_F))
    assert "new_vendor_iban" in env.codes(before)

    response = import_vendors(client, good.encode("cp1252"))
    assert response.status_code == 200, response.text

    # L'import ne blanchit pas la facture déjà reçue : le signal reste, deux personnes signent.
    url = f"/api/documents/{before['id']}/review"
    again = client.post(url, json={"values": {"purchase_order": "X"}, "approve": False}).json()
    assert "new_vendor_iban" in env.codes(again)
    first = client.post(url, json={"values": {}}).json()
    assert first["status"] == "needs_review" and first["approvals_needed"] == 2

    # Factures reçues après l'import : l'IBAN importé est connu.
    after = env.upload(NEW_VENDOR.but(number="I-2", iban=IBAN_F, unit_price=Decimal("400")))
    assert after["status"] == "approved", after["issues"]
    changed = env.upload(NEW_VENDOR.but(number="I-3", iban=IBAN_G, unit_price=Decimal("300")))
    assert "iban_changed" in env.codes(changed)
    borrowed = env.upload(KNOWN.but(number="I-4", iban=IBAN_F))
    assert {"iban_of_other_vendor", "iban_changed"} & env.codes(borrowed)
    # Facture au nom du fournisseur connu mais au n° de TVA du fournisseur importé : l'IBAN
    # importé n'est pas emprunté.
    mixed = env.upload(KNOWN.but(number="I-5", vendor_vat=vendor, iban=IBAN_F))
    assert mixed["status"] == "needs_review"
    assert {"iban_changed", "iban_of_other_vendor"} & env.codes(mixed)

    # Trace : qui a importé, dans le journal chaîné.
    assert env.store.verify_audit_log().ok
    with env.store.connect() as db:
        payloads = [r[0] for r in db.execute("SELECT payload FROM audit_log")]
    assert any('"vendor_import"' in p and '"alice"' in p for p in payloads)


# --- Bons de commande --------------------------------------------------------------------------


def import_orders(client: TestClient, content: bytes | str) -> Any:
    body = content.encode() if isinstance(content, str) else content
    return client.post("/api/purchase-orders/import", files=[("file", ("commandes.csv", body))])


@pytest.mark.grille("A5", "bons_de_commande")
def test_invoices_are_matched_against_imported_purchase_orders(env: Env) -> None:
    client = env.client
    # Sans fichier de commandes : aucun signal.
    first = env.upload(KNOWN.but(number="P-0"), order="BC-404")
    assert first["status"] == "approved"

    login(client, "bob")
    assert import_orders(client, "numero;montant_ttc\nBC-1;1200\n").status_code == 403
    login(client, "alice")
    for label, bad in {
        "nan": "numero;montant_ttc\nBC-1;nan\n",
        "infini": "numero;montant_ttc\nBC-1;inf\n",
        "énorme": "numero;montant_ttc\nBC-1;1e400\n",
        "chiffres arabes": "numero;montant_ttc\nBC-1;١٢٠٠\n",
        "colonne absente": "numero;montant\nBC-1;1200\n",
        "numéro vide": "numero;montant_ttc\n;1200\n",
        "encodage": b"numero;montant_ttc\n\x81\x8d;1200\n",
    }.items():
        response = import_orders(client, bad)
        assert response.status_code == 422, (label, response.text)

    response = import_orders(client, "numero;montant_ttc\nBC-1;1 200,00\nBC-2;600.00\n")
    assert response.status_code == 200, response.text
    assert response.json() == {"orders": 2}

    matched = env.upload(KNOWN.but(number="P-1"), order="bc 1")
    assert matched["status"] == "approved", matched["issues"]
    near = env.upload(KNOWN.but(number="P-2", unit_price=Decimal("504.00")), order="BC-1")
    assert near["status"] == "approved", "1 209,60 pour 1 200 : dans la tolérance de 1 %"
    off = env.upload(KNOWN.but(number="P-3"), order="BC-2")
    assert off["status"] == "needs_review" and "po_amount_mismatch" in env.codes(off)
    unknown = env.upload(KNOWN.but(number="P-4"), order="BC-9")
    assert unknown["status"] == "needs_review" and "po_unknown" in env.codes(unknown)
    none = env.upload(KNOWN.but(number="P-5"))
    assert none["status"] == "approved"

    # Corriger le n° de commande relance le rapprochement.
    url = f"/api/documents/{off['id']}/review"
    fixed = client.post(url, json={"values": {"purchase_order": "BC-1"}}).json()
    assert "po_amount_mismatch" not in env.codes(fixed)
    assert env.store.verify_audit_log().ok
    with env.store.connect() as db:
        payloads = [r[0] for r in db.execute("SELECT payload FROM audit_log")]
    assert any('"purchase_order_import"' in p and '"alice"' in p for p in payloads)


def test_amount_issue_messages_do_not_leak_the_whole_csv(env: Env) -> None:
    line = "numero;montant_ttc\n" + "".join(f"BC-{n};abc\n" for n in range(500))
    response = import_orders(env.client, line)
    assert response.status_code == 422
    assert len(response.json()["detail"]) < 2000
    assert re.search(r"ligne 2\b", response.json()["detail"])


# --- Relecture du diff A5 ----------------------------------------------------------------------


def rule_codes(store: Store, invoice: Invoice) -> set[str]:
    """Contrôles d'une facture reçue après tous les imports (numéro de document élevé)."""
    return {i.code for i in validate(invoice, store.rule_context(10**6, REF))}


SA, SB = siren("51234567"), siren("61234567")
IA, IB = fr_iban("10004000031234567890143"), fr_iban("20004000031234567890143")


def test_an_identifier_alone_does_not_lend_the_iban_of_a_nameless_vendor(env: Env) -> None:
    content = f"nom;siren;tva;iban\nAcme;{SA};;{IA}\n;{SB};;{IB}\n"
    assert import_vendors(env.client, content).status_code == 200
    bank_errors = {"iban_changed", "iban_of_other_vendor", "iban_like_other_vendor"}
    # Facture au nom d'Acme, au SIREN du fournisseur sans nom, et à son IBAN.
    borrowed = Invoice(vendor=Party(name="Acme", siren=SB, iban=IB), total=Decimal("10.00"))
    assert bank_errors & rule_codes(env.store, borrowed)
    # SIREN d'Acme, autre nom, IBAN nouveau : ce n'est pas un simple premier IBAN.
    renamed = Invoice(
        vendor=Party(name="Etablissements Durand", siren=SA, iban=fr_iban("3" * 23)),
        total=Decimal("10.00"),
    )
    assert bank_errors & rule_codes(env.store, renamed)
    # Cas légitimes : même fournisseur, nom écrit autrement ; fournisseur sans nom importé.
    same = Invoice(vendor=Party(name="ACME SAS", siren=SA, iban=IA), total=Decimal("10.00"))
    assert not ({"new_vendor_iban"} | bank_errors) & rule_codes(env.store, same)
    nameless = Invoice(vendor=Party(name="Bernard", siren=SB, iban=IB), total=Decimal("10.00"))
    assert not ({"new_vendor_iban"} | bank_errors) & rule_codes(env.store, nameless)


@pytest.mark.parametrize(
    ("printed", "company"),
    [
        ("Boulangerie Durand SARL", "SARL Boulangerie Durand"),
        ("Dupont & Fils", "Dupont et Fils"),
        ("Ets Martin", "Martin SAS"),
        ("Établissements Martin", "Ets Martin"),
        ("Société Générale du Bâtiment", "Societe Generale du Batiment"),
    ],
)
def test_same_company_written_differently_is_not_a_customer_mismatch(
    printed: str, company: str
) -> None:
    context = RuleContext(today=REF, company=Company(siren=COMPANY, name=company))
    invoice = Invoice(customer=Party(name=printed), total=Decimal("10.00"))
    assert "customer_name_mismatch" not in {i.code for i in validate(invoice, context)}


def test_another_company_name_is_still_a_customer_mismatch() -> None:
    context = RuleContext(today=REF, company=Company(siren=COMPANY, name="Boulangerie Durand"))
    invoice = Invoice(customer=Party(name="Garage Lefèvre"), total=Decimal("10.00"))
    assert "customer_name_mismatch" in {i.code for i in validate(invoice, context)}


def test_an_oversized_csv_field_is_refused_not_a_server_error(env: Env) -> None:
    field = "1" * 200_000
    vendors = import_vendors(env.client, f"nom;siren;tva;iban\nX;{field};;\n")
    assert vendors.status_code == 422, vendors.text
    orders = import_orders(env.client, f"numero;montant_ttc\n{field};10\n")
    assert orders.status_code == 422, orders.text


def test_a_vendor_file_refused_by_the_database_imports_nothing(env: Env) -> None:
    # Chaque ligne est valide seule ; la seconde contredit la première une fois en base.
    same_siren = f"nom;siren;tva;iban\nX;{SA};BE0123456749;{IA}\nX;{SA};BE0234567873;\n"
    response = import_vendors(env.client, same_siren)
    assert response.status_code == 422 and "ligne 3" in response.json()["detail"]
    assert env.client.get("/api/vendors").json() == []
    two_vendors = f"nom;siren;tva;iban\nA;{SA};BE0123456749;{IA}\nB;{SB};;\nC;{SB};BE0123456749;\n"
    response = import_vendors(env.client, two_vendors)
    assert response.status_code == 422 and "ligne 4" in response.json()["detail"]
    assert env.client.get("/api/vendors").json() == []


def test_purchase_orders_accept_credit_notes_partial_invoices_and_longer_references(
    env: Env,
) -> None:
    content = "numero;montant_ttc\nBC-002;500\nBC-003;1200\n"
    assert import_orders(env.client, content).status_code == 200

    def codes(reference: str, total: str) -> set[str]:
        invoice = Invoice(purchase_order=reference, total=Decimal(total))
        return rule_codes(env.store, invoice) & {"po_unknown", "po_amount_mismatch", "po_partial"}

    assert codes("BC-002", "-500") == set()
    assert codes("BC-003", "600") == {"po_partial"}
    assert codes("BC-003", "1300") == {"po_amount_mismatch"}
    assert codes("PO BC-002", "500") == set()
    assert codes("BC-002 / lot 2", "500") == set()
    assert codes("BC-9", "500") == {"po_unknown"}


@pytest.mark.parametrize("amount", ["1_000", "1e5", "1E-100000", "-0", "-0,00", "1,2,3", "+5"])
def test_odd_amounts_are_refused_in_purchase_orders(env: Env, amount: str) -> None:
    response = import_orders(env.client, f"numero;montant_ttc\nBC-1;{amount}\n")
    assert response.status_code == 422, amount


@pytest.mark.parametrize(
    ("amount", "value"),
    [("1 200,50", "1200.50"), ("1.200,50", "1200.50"), ("1,200.50", "1200.50"), ("-12.5", "-12.5")],
)
def test_usual_amounts_are_read_in_purchase_orders(env: Env, amount: str, value: str) -> None:
    response = import_orders(env.client, f'numero;montant_ttc\nBC-1;"{amount}"\n')
    assert response.status_code == 200, response.text
    order = env.store.purchase_order("BC-1")
    assert order is not None and order.amount == Decimal(value)


def test_csv_errors_cite_the_physical_line(env: Env) -> None:
    content = 'numero;montant_ttc\n"BC\n1";100\nBC-2;abc\n'
    response = import_orders(env.client, content)
    assert response.status_code == 422
    assert "ligne 4" in response.json()["detail"], response.json()["detail"]


@pytest.mark.parametrize("reason", ["motif\x00caché", "bip\x07", "a\x1bb"])
def test_rejection_reason_with_control_characters_is_refused(env: Env, reason: str) -> None:
    doc = env.upload(NEW_VENDOR.but(number="C-1", iban=IBAN_F))
    response = env.client.post(f"/api/documents/{doc['id']}/reject", json={"reason": reason})
    assert response.status_code == 422
    assert env.doc(doc["id"])["status"] == "needs_review"


@pytest.mark.parametrize("version", [8, 9])
def test_databases_of_versions_8_and_9_migrate_without_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    import invoice_ai.storage.db as db_module

    path = tmp_path / "old.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:version])
        assert Store(path).schema_version == version
    db = sqlite3.connect(path)
    db.execute(
        "INSERT INTO documents (filename, path, sha256, status, created_at, updated_at, version)"
        " VALUES ('a.pdf', 'x', 'h', 'needs_review', 't', 't', 3)"
    )
    if version >= 9:
        db.execute("INSERT INTO mail_cursors VALUES ('INBOX', 7, 42, 't')")
    db.commit()
    db.close()
    store = Store(path)
    assert store.schema_version == len(MIGRATIONS)
    row = store.get(1)
    assert row is not None and (row.filename, row.status, row.version) == (
        "a.pdf",
        "needs_review",
        3,
    )
    with store.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        cursors = conn.execute("SELECT mailbox, last_uid FROM mail_cursors").fetchall()
    assert [tuple(c) for c in cursors] == ([("INBOX", 42)] if version >= 9 else [])
    store.reject(1, "alice", "hors périmètre")
    assert store.verify_audit_log().ok
