"""Réception automatique (GRILLE.md, A4) : dossier surveillé et boîte IMAP en TLS.

Aucun vrai serveur ni vrai compte : la boîte est le faux serveur local de `tests/imap_fake.py`
(vrai TLS, certificat d'une autorité de test), le dossier est un dossier temporaire.
"""

from __future__ import annotations

import logging
import ssl
import threading
import time
from email.message import EmailMessage
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from invoice_ai.api.app import AppConfig, create_app
from invoice_ai.domain.models import RawInvoice
from invoice_ai.ocr.loader import LoadedDocument
from invoice_ai.reception import (
    FolderPoller,
    ImapSettings,
    MailboxPoller,
    imap_settings,
    ingest,
    receivers,
    safe_filename,
    tls_context,
)
from invoice_ai.storage.db import Store
from invoice_ai.worker import Worker
from tests.einvoice_samples import cii_xml
from tests.imap_fake import CA_FILE, FakeImap
from tests.test_api import FixedExtractor

USER = "factures@pme.test"
PASSWORD = "Sésame-ïmap-秘密-42"
"""Mot de passe de test, non ASCII exprès : l'encodage ne doit jamais le recopier ailleurs."""
ASCII_PASSWORD = "simple-ascii-pass-9"

PDF = b"%PDF-1.4\n% facture de test\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"png-de-test"
JPG = b"\xff\xd8\xff\xe0" + b"jpg-de-test"
TIFF = b"II*\x00" + b"tiff-de-test"


def no_loader(path: Path) -> LoadedDocument:
    raise AssertionError("aucun document ne doit être lu dans ces tests")


def store_at(tmp_path: Path) -> Store:
    return Store(tmp_path / "data" / "invoice-ai.sqlite3")


def settings(fake: FakeImap, **changes: object) -> ImapSettings:
    values: dict[str, object] = {
        "host": "127.0.0.1",
        "port": fake.port,
        "user": USER,
        "password": fake.password,
        "security": "tls" if fake.mode == "tls" else "starttls",
        "ca_file": CA_FILE,
    }
    values.update(changes)
    return ImapSettings(**values)  # type: ignore[arg-type]


def mail(*attachments: tuple[bytes, str, str, str], body: str = "Bonjour") -> bytes:
    """Courriel avec des pièces jointes (contenu, type MIME, nom, disposition)."""
    msg = EmailMessage()
    msg["From"] = "Fournisseur Secret <compta@fournisseur-secret.test>"
    msg["To"] = USER
    msg["Subject"] = "Sujet confidentiel 7731"
    msg.set_content(body)
    for content, mime, name, disposition in attachments:
        maintype, subtype = mime.split("/")
        msg.add_attachment(
            content, maintype=maintype, subtype=subtype, filename=name, disposition=disposition
        )
    return msg.as_bytes()


def poller(store: Store, tmp_path: Path, imap: ImapSettings) -> MailboxPoller:
    return MailboxPoller(store=store, files_dir=tmp_path / "data" / "files", settings=imap)


def everything_written(tmp_path: Path) -> bytes:
    """Tout ce que le logiciel a écrit sur le disque : base, journal SQLite, fichiers."""
    return b"".join(p.read_bytes() for p in (tmp_path / "data").rglob("*") if p.is_file())


def secret_forms(password: str) -> list[bytes]:
    return [password.encode("utf-8"), password.encode("utf-16-le"), password.encode("utf-16-be")]


# --- Dossier surveillé --------------------------------------------------------------------------


@pytest.mark.grille("A4", "dossier_surveille")
def test_watched_folder_takes_a_stable_file_once_and_moves_it(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    inbox = tmp_path / "depot"
    inbox.mkdir()
    watcher = FolderPoller(store=store, files_dir=tmp_path / "data" / "files", folder=inbox)
    (inbox / "facture.pdf").write_bytes(PDF)

    assert watcher.poll_once() == 0, "un fichier vu une seule fois peut être en cours d'écriture"
    assert watcher.poll_once() == 1
    assert not (inbox / "facture.pdf").exists()
    assert (inbox / "traités" / "facture.pdf").read_bytes() == PDF
    [row] = store.documents()
    assert row.filename == "facture.pdf" and row.status == "queued"
    assert watcher.poll_once() == 0, "les sous-dossiers traités et refusés ne sont pas relus"


def test_file_still_growing_is_not_taken(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    inbox = tmp_path / "depot"
    inbox.mkdir()
    watcher = FolderPoller(store=store, files_dir=tmp_path / "data" / "files", folder=inbox)
    target = inbox / "scan.pdf"
    target.write_bytes(PDF)
    watcher.poll_once()
    with target.open("ab") as out:
        out.write(b"suite de la page\n" * 50)
    assert watcher.poll_once() == 0, "la taille a changé : le scanner écrit encore"
    assert watcher.poll_once() == 1
    [row] = store.documents()
    assert Path(row.path).read_bytes() == PDF + b"suite de la page\n" * 50


def test_refused_files_go_to_the_refused_folder(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    inbox = tmp_path / "depot"
    inbox.mkdir()
    watcher = FolderPoller(store=store, files_dir=tmp_path / "data" / "files", folder=inbox)
    (inbox / "programme.exe").write_bytes(b"MZ\x90\x00")
    (inbox / "faux.pdf").write_bytes(b"<html>pas un pdf</html>")
    (inbox / "téléchargement.pdf.part").write_bytes(b"%PDF-1.4 incomplet")
    (inbox / "~$verrou.pdf").write_bytes(b"%PDF-1.4 verrou")
    watcher.poll_once()
    assert watcher.poll_once() == 0
    assert store.documents() == []
    assert sorted(p.name for p in (inbox / "refusés").iterdir()) == ["faux.pdf", "programme.exe"]
    assert (inbox / "téléchargement.pdf.part").exists(), "téléchargement en cours : pas touché"
    assert (inbox / "~$verrou.pdf").exists(), "fichier de verrou d'un éditeur : pas touché"


def test_same_name_twice_does_not_overwrite_the_processed_copy(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    inbox = tmp_path / "depot"
    inbox.mkdir()
    watcher = FolderPoller(store=store, files_dir=tmp_path / "data" / "files", folder=inbox)
    for content in (PDF, PDF + b"autre facture"):
        (inbox / "scan.pdf").write_bytes(content)
        watcher.poll_once()
        watcher.poll_once()
    kept = sorted(p.read_bytes() for p in (inbox / "traités").iterdir())
    assert kept == sorted([PDF, PDF + b"autre facture"])
    assert len(store.documents()) == 2


def test_oversized_file_is_refused_without_being_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("invoice_ai.reception.MAX_BYTES", 100)
    store = store_at(tmp_path)
    inbox = tmp_path / "depot"
    inbox.mkdir()
    watcher = FolderPoller(store=store, files_dir=tmp_path / "data" / "files", folder=inbox)
    (inbox / "enorme.pdf").write_bytes(PDF + b"x" * 200)
    watcher.poll_once()
    watcher.poll_once()
    assert store.documents() == []
    assert (inbox / "refusés" / "enorme.pdf").exists()


# --- IMAP : TLS obligatoire ---------------------------------------------------------------------


@pytest.mark.grille("A4", "imap_tls")
def test_imap_without_tls_is_refused_and_the_password_never_leaves_in_clear(
    tmp_path: Path,
) -> None:
    for security in ("none", "plain", "ssl-off", "tls-optional"):
        with pytest.raises(ValueError, match="TLS"):
            imap_settings(
                {
                    "INVOICE_AI_IMAP_HOST": "imap.pme.test",
                    "INVOICE_AI_IMAP_USER": USER,
                    "INVOICE_AI_IMAP_PASSWORD": PASSWORD,
                    "INVOICE_AI_IMAP_SECURITY": security,
                }
            )
    with pytest.raises(ValueError, match="TLS"):
        ImapSettings(host="h", port=143, user=USER, password=PASSWORD, security="none")

    store = store_at(tmp_path)
    # Serveur sans TLS : le client IMAPS échoue à la poignée de main, rien d'autre n'est envoyé.
    with FakeImap(USER, PASSWORD, mode="plain") as plain:
        plain.add(mail((PDF, "application/pdf", "f.pdf", "attachment")))
        with pytest.raises(ssl.SSLError):
            poller(store, tmp_path, settings(plain, security="tls")).poll_once()
        assert plain.logins == []
        assert not any(form in bytes(plain.received) for form in secret_forms(PASSWORD))
    # STARTTLS exigé mais non proposé : abandon avant LOGIN.
    with FakeImap(USER, PASSWORD, mode="starttls", offer_starttls=False) as stripped:
        with pytest.raises(Exception, match="STARTTLS"):
            poller(store, tmp_path, settings(stripped)).poll_once()
        assert stripped.logins == []
        assert not any(form in bytes(stripped.received) for form in secret_forms(PASSWORD))
        assert not any(c.startswith("LOGIN") or "AUTHENTICATE" in c for c in stripped.commands)
    assert store.documents() == []


def test_untrusted_certificate_is_refused_before_login(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(mail((PDF, "application/pdf", "f.pdf", "attachment")))
        with pytest.raises(ssl.SSLCertVerificationError):
            # Sans l'autorité de test, le certificat du faux serveur n'est pas reconnu.
            poller(store, tmp_path, settings(fake, ca_file=None)).poll_once()
        assert fake.logins == []
    assert store.documents() == []


def test_tls_context_verifies_certificate_and_host_name() -> None:
    context = tls_context(ImapSettings(host="h", port=993, user=USER, password=PASSWORD))
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_starttls_logs_in_only_after_tls(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD, mode="starttls") as fake:
        fake.add(mail((PDF, "application/pdf", "f.pdf", "attachment")))
        assert poller(store, tmp_path, settings(fake)).poll_once() == 1
        assert fake.logins == [(USER, True)]


def test_imaps_mailbox_is_read_without_changing_it(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(mail((PDF, "application/pdf", "f.pdf", "attachment")))
        assert poller(store, tmp_path, settings(fake)).poll_once() == 1
        assert fake.logins == [(USER, True)]
        verbs = {c.split(" ")[1].upper() for c in fake.commands if " " in c}
        assert "EXAMINE" in verbs, "boîte ouverte en lecture seule"
        assert not {"STORE", "EXPUNGE", "COPY", "MOVE", "SELECT"} & verbs


# --- Pièces jointes -----------------------------------------------------------------------------


@pytest.mark.grille("A4", "pieces_jointes_types")
def test_pdf_image_and_xml_attachments_are_taken_others_ignored(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    xml = cii_xml()
    message = mail(
        (PDF, "application/pdf", "../../../Windows/facture.pdf", "attachment"),
        (PNG, "image/png", "scan.png", "attachment"),
        (JPG, "image/jpeg", "photo.JPG", "inline"),  # Apple Mail : pièce jointe « inline »
        (TIFF, "image/tiff", "CON.tif", "attachment"),
        (xml, "application/xml", "factur-x.xml", "attachment"),
        (PDF + b"sans extension", "application/pdf", "facture", "attachment"),
        (b"PK\x03\x04docx", "application/octet-stream", "devis.docx", "attachment"),
        (b"MZ\x90\x00", "application/octet-stream", "facture.pdf.exe", "attachment"),
        (b"<html>pas un pdf</html>", "application/pdf", "faux.pdf", "attachment"),
        (b"texte", "text/plain", "notes.txt", "attachment"),
    )
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(message)
        assert poller(store, tmp_path, settings(fake)).poll_once() == 6
    rows = store.documents()
    names = sorted(row.filename for row in rows)
    assert names == sorted(
        ["facture.pdf", "scan.png", "photo.JPG", "_CON.tif", "factur-x.xml", "facture.pdf"]
    )
    files_dir = tmp_path / "data" / "files"
    for row in rows:
        assert Path(row.path).parent == files_dir, "le fichier reste dans le dossier des pièces"
    assert {Path(row.path).suffix for row in rows} == {".pdf", ".png", ".jpg", ".tif", ".xml"}
    assert any(Path(row.path).read_bytes() == xml for row in rows)


def test_embedded_signature_logo_is_not_an_invoice(tmp_path: Path) -> None:
    msg = EmailMessage()
    msg["Subject"] = "logo"
    msg.set_content("texte")
    msg.add_alternative("<p>Bonjour <img src='cid:logo'></p>", subtype="html")
    html = msg.get_payload()[1]  # type: ignore[index]
    html.add_related(
        PNG,
        maintype="image",
        subtype="png",
        cid="<logo>",
        filename="logo.png",
        disposition="inline",
    )
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(msg.as_bytes())
        assert poller(store, tmp_path, settings(fake)).poll_once() == 0
    assert store.documents() == []


def test_oversized_attachment_and_message_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("invoice_ai.reception.MAX_BYTES", 100)
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(mail((PDF + b"x" * 200, "application/pdf", "gros.pdf", "attachment")))
        monkeypatch.setattr("invoice_ai.reception.MAX_MESSAGE_BYTES", 10_000)
        fake.add(mail((PDF, "application/pdf", "f.pdf", "attachment"), body="y" * 20_000))
        assert poller(store, tmp_path, settings(fake)).poll_once() == 0
        assert fake.fetched == [1], "un courriel trop gros n'est pas téléchargé"
    assert store.documents() == []


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("../../etc/passwd.pdf", "passwd.pdf"),
        ("..\\..\\Windows\\win.pdf", "win.pdf"),
        ("C:\\Users\\x\\facture.pdf", "facture.pdf"),
        ("NUL", "_NUL"),
        ("lpt1.pdf", "_lpt1.pdf"),
        ("com9.tar.xml", "_com9.tar.xml"),
        ("fac<ture>?.pdf", "fac_ture__.pdf"),
        ("facture\u202efdp.exe", "facturefdp.exe"),
        ("  ..  ", "piece-jointe"),
        ("", "piece-jointe"),
        (None, "piece-jointe"),
        ("trailing. ", "trailing"),
        ("a" * 300 + ".pdf", "a" * 146 + ".pdf"),
    ],
)
def test_attachment_names_are_cleaned(given: str | None, expected: str) -> None:
    assert safe_filename(given) == expected


# --- Une seule fois -----------------------------------------------------------------------------


@pytest.mark.grille("A4", "une_seule_fois")
def test_same_file_by_mail_twice_and_by_folder_is_processed_once(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    files_dir = tmp_path / "data" / "files"
    inbox = tmp_path / "depot"
    inbox.mkdir()
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(mail((PDF, "application/pdf", "facture.pdf", "attachment")))
        fake.add(mail((PDF, "application/pdf", "copie.pdf", "attachment")))
        first = poller(store, tmp_path, settings(fake))
        assert first.poll_once() == 1
        assert first.poll_once() == 0
        # Redémarrage du service : nouvelle instance, même base, rien n'est relu.
        assert poller(store, tmp_path, settings(fake)).poll_once() == 0
        assert sorted(fake.fetched) == [1, 2], "chaque courriel est téléchargé une seule fois"
        fake.add(mail((PDF, "application/pdf", "relance.pdf", "attachment")))
        assert first.poll_once() == 0
        assert sorted(fake.fetched) == [1, 2, 3]
    (inbox / "scan.pdf").write_bytes(PDF)
    watcher = FolderPoller(store=store, files_dir=files_dir, folder=inbox)
    watcher.poll_once()
    assert watcher.poll_once() == 0
    assert (inbox / "traités" / "scan.pdf").exists()
    assert len(store.documents()) == 1


def test_failed_document_is_not_requeued_by_a_new_arrival(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    files_dir = tmp_path / "data" / "files"
    row, created = ingest(store, files_dir, "f.pdf", PDF, "réception IMAP")
    assert created
    store.claim_next()
    store.mark_failed(row.id, "illisible")
    again, created = ingest(store, files_dir, "f.pdf", PDF, "réception IMAP")
    assert not created and again.id == row.id
    assert store.get(row.id).status == "failed"  # type: ignore[union-attr]


def test_concurrent_arrivals_of_the_same_file_make_one_document(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    files_dir = tmp_path / "data" / "files"
    errors: list[BaseException] = []
    start = threading.Barrier(6)

    def arrive() -> None:
        start.wait()
        try:
            ingest(store, files_dir, "f.pdf", PDF, "réception")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=arrive) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(store.documents()) == 1


def test_new_uidvalidity_rereads_but_does_not_duplicate(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(mail((PDF, "application/pdf", "f.pdf", "attachment")))
        assert poller(store, tmp_path, settings(fake)).poll_once() == 1
        fake.uidvalidity = 2
        assert poller(store, tmp_path, settings(fake)).poll_once() == 0
        assert fake.fetched == [1, 1]
    assert len(store.documents()) == 1


# --- Courriel sans pièce jointe valide ----------------------------------------------------------


@pytest.mark.grille("A4", "courriel_sans_piece_jointe")
def test_mail_without_valid_attachment_is_ignored_and_logged_without_content(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD) as fake:
        plain_uid = fake.add(mail(body="Corps confidentiel 5512"))
        bad_uid = fake.add(
            mail(
                (b"PK\x03\x04", "application/zip", "archive-secrète.zip", "attachment"),
                body="Corps confidentiel 5512",
            )
        )
        with caplog.at_level(logging.DEBUG):
            imap = poller(store, tmp_path, settings(fake))
            assert imap.poll_once() == 0
            assert imap.poll_once() == 0
        assert fake.fetched == [plain_uid, bad_uid], "marqué traité : pas relu en boucle"
    assert store.documents() == []
    text = caplog.text
    for uid in (plain_uid, bad_uid):
        assert f"courriel {uid} : aucune pièce jointe valide, ignoré" in text
    for secret in (
        "Sujet confidentiel",
        "Corps confidentiel",
        "fournisseur-secret",
        "Fournisseur Secret",
        "archive-secrète",
    ):
        assert secret not in text
        assert secret not in everything_written(tmp_path).decode("utf-8", "replace")


# --- Mot de passe IMAP --------------------------------------------------------------------------


@pytest.mark.grille("A4", "secret_imap_absent")
def test_imap_password_is_never_in_database_log_error_or_repr(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = store_at(tmp_path)
    with caplog.at_level(logging.DEBUG):
        # Mot de passe non ASCII accepté (AUTHENTICATE PLAIN en UTF-8).
        with FakeImap(USER, PASSWORD) as fake:
            fake.add(mail((PDF, "application/pdf", "f.pdf", "attachment")))
            good = poller(store, tmp_path, settings(fake))
            assert good.poll_once() == 1
            assert fake.logins == [(USER, True)]
        # Mot de passe refusé : le serveur recopie le mot de passe dans sa réponse.
        with FakeImap(USER, "autre-mot-de-passe") as fake:
            bad = poller(store, tmp_path, settings(fake, password=PASSWORD))
            bad.interval = 0.01
            thread = bad.start()
            time.sleep(0.3)
            bad.stop.set()
            thread.join(5)
            assert not thread.is_alive()
            assert fake.connections >= 2, "une panne se réessaie"
        # Serveur sans AUTH=PLAIN : un mot de passe non ASCII ne passe pas par LOGIN.
        with FakeImap(USER, PASSWORD, auth_plain=False) as fake:
            with pytest.raises(Exception) as caught:
                poller(store, tmp_path, settings(fake)).poll_once()
            assert fake.logins == []
            assert not any(form in bytes(fake.received) for form in secret_forms(PASSWORD))
        # Serveur injoignable.
        with FakeImap(USER, PASSWORD) as fake:
            port = fake.port
        with pytest.raises(OSError):
            poller(store, tmp_path, settings(fake, port=port)).poll_once()

    shown = [
        caplog.text,
        repr(good),
        str(good),
        repr(good.settings),
        repr(caught.value),
        str(caught.value),
        repr(caught.value.args),
        str(caught.value.__cause__),
        str(caught.value.__context__),
    ]
    for text in shown:
        assert PASSWORD not in text
        assert "Sésame" not in text
    written = everything_written(tmp_path)
    assert not any(form in written for form in secret_forms(PASSWORD))
    assert "réception IMAP" in caplog.text, "la panne est journalisée"

    for missing in ("INVOICE_AI_IMAP_USER", "INVOICE_AI_IMAP_PASSWORD"):
        env = {
            "INVOICE_AI_IMAP_HOST": "imap.pme.test",
            "INVOICE_AI_IMAP_USER": USER,
            "INVOICE_AI_IMAP_PASSWORD": PASSWORD,
            "INVOICE_AI_IMAP_PORT": "pas-un-port",
        }
        with pytest.raises(ValueError) as error:
            imap_settings({k: v for k, v in env.items() if k != missing})
        assert PASSWORD not in str(error.value)


def test_password_is_absent_from_health_and_metrics(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    files_dir = tmp_path / "data" / "files"
    worker = Worker(
        store=store, loader=no_loader, extractor=FixedExtractor(RawInvoice()), model="x"
    )
    found = receivers(
        {
            "INVOICE_AI_IMAP_HOST": "127.0.0.1",
            "INVOICE_AI_IMAP_PORT": "9",
            "INVOICE_AI_IMAP_USER": USER,
            "INVOICE_AI_IMAP_PASSWORD": PASSWORD,
            "INVOICE_AI_RECEPTION_INTERVAL": "3600",
        },
        store,
        files_dir,
    )
    config = AppConfig(
        store=store,
        files_dir=files_dir,
        worker=worker,
        background_workers=0,
        allowed_hosts=("testserver",),
        metrics_token="jeton-metriques",
        receivers=tuple(found),
    )
    with TestClient(create_app(config)) as client:
        health = client.get("/health").text
        metrics = client.get("/metrics", headers={"Authorization": "Bearer jeton-metriques"}).text
    assert PASSWORD not in health + metrics + repr(config)


# --- Fil de fond de `serve` ---------------------------------------------------------------------


def test_receivers_follow_the_environment(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    files_dir = tmp_path / "data" / "files"
    assert receivers({}, store, files_dir) == [], "désactivé par défaut"
    inbox = tmp_path / "depot"
    found = receivers(
        {
            "INVOICE_AI_WATCH_DIR": str(inbox),
            "INVOICE_AI_IMAP_HOST": "imap.pme.test",
            "INVOICE_AI_IMAP_USER": USER,
            "INVOICE_AI_IMAP_PASSWORD": PASSWORD,
            "INVOICE_AI_IMAP_SECURITY": "starttls",
            "INVOICE_AI_IMAP_FOLDER": "Factures",
        },
        store,
        files_dir,
    )
    [folder, mailbox] = found
    assert isinstance(folder, FolderPoller) and folder.folder == inbox and inbox.is_dir()
    assert isinstance(mailbox, MailboxPoller)
    assert mailbox.settings.port == 143 and mailbox.settings.folder == "Factures"
    with pytest.raises(ValueError, match="INVOICE_AI_RECEPTION_INTERVAL"):
        receivers({"INVOICE_AI_RECEPTION_INTERVAL": "0"}, store, files_dir)


def test_mailbox_outage_does_not_stop_the_service_and_is_retried(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(mail((PDF, "application/pdf", "f.pdf", "attachment")))
        imap = poller(store, tmp_path, settings(fake))
        imap.interval = 0.01
        calls = {"n": 0}
        real = imap.connect

        def flaky(s: ImapSettings):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            if calls["n"] < 3:
                raise ConnectionRefusedError("panne")
            return real(s)

        imap.connect = flaky
        thread = imap.start()
        deadline = time.monotonic() + 10
        while not store.documents() and time.monotonic() < deadline:
            time.sleep(0.02)
        imap.stop.set()
        thread.join(5)
    assert not thread.is_alive()
    assert len(store.documents()) == 1 and calls["n"] >= 3


def test_serve_starts_and_stops_the_receivers(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    files_dir = tmp_path / "data" / "files"
    inbox = tmp_path / "depot"
    inbox.mkdir()
    watcher = FolderPoller(store=store, files_dir=files_dir, folder=inbox, interval=0.01)
    worker = Worker(
        store=store, loader=no_loader, extractor=FixedExtractor(RawInvoice()), model="x"
    )
    config = AppConfig(
        store=store,
        files_dir=files_dir,
        worker=worker,
        background_workers=0,
        allowed_hosts=("testserver",),
        receivers=(watcher,),
    )
    with TestClient(create_app(config)):
        (inbox / "f.pdf").write_bytes(PDF)
        deadline = time.monotonic() + 10
        while not store.documents() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(store.documents()) == 1
        assert any(t.name == "invoice-reception" for t in threading.enumerate())
    assert watcher.stop.is_set()
    time.sleep(0.1)
    assert not any(t.name == "invoice-reception" for t in threading.enumerate())


def test_serve_refuses_a_mailbox_without_tls_and_hides_the_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.test_startup import serve_with

    monkeypatch.setenv("INVOICE_AI_IMAP_HOST", "imap.pme.test")
    monkeypatch.setenv("INVOICE_AI_IMAP_USER", USER)
    monkeypatch.setenv("INVOICE_AI_IMAP_PASSWORD", PASSWORD)
    monkeypatch.setenv("INVOICE_AI_IMAP_SECURITY", "none")
    code, started = serve_with(monkeypatch, tmp_path / "a")
    out = capsys.readouterr()
    assert code == 1 and started == []
    assert "TLS" in out.err and PASSWORD not in out.err + out.out


def test_serve_starts_the_receivers_and_forgets_the_password_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    import invoice_ai.api.app as app_module
    from tests.test_startup import serve_with

    configs: list[AppConfig] = []
    real_create = app_module.create_app

    def capture(config: AppConfig) -> object:
        configs.append(config)
        return real_create(config)

    monkeypatch.setattr(app_module, "create_app", capture)
    monkeypatch.setenv("INVOICE_AI_WATCH_DIR", str(tmp_path / "depot"))
    monkeypatch.setenv("INVOICE_AI_IMAP_HOST", "imap.pme.test")
    monkeypatch.setenv("INVOICE_AI_IMAP_USER", USER)
    monkeypatch.setenv("INVOICE_AI_IMAP_PASSWORD", PASSWORD)
    code, started = serve_with(monkeypatch, tmp_path / "b")
    assert code == 0 and started == ["uvicorn"]
    assert "INVOICE_AI_IMAP_PASSWORD" not in os.environ, "Tesseract n'en hérite pas"
    [config] = configs
    assert [type(r).__name__ for r in config.receivers] == ["FolderPoller", "MailboxPoller"]
    data = tmp_path / "b"
    logged = "".join(p.read_text("utf-8") for p in data.rglob("invoice-ai.log*"))
    assert "réception automatique" in logged and PASSWORD not in logged


def test_forwarded_mail_attachment_is_taken(tmp_path: Path) -> None:
    inner = EmailMessage()
    inner["Subject"] = "facture d'origine"
    inner.set_content("ci-joint")
    inner.add_attachment(PDF, maintype="application", subtype="pdf", filename="origine.pdf")
    outer = EmailMessage()
    outer["Subject"] = "TR: facture"
    outer.set_content("je transfère")
    outer.add_attachment(inner)
    store = store_at(tmp_path)
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(outer.as_bytes())
        assert poller(store, tmp_path, settings(fake)).poll_once() == 1
    assert [row.filename for row in store.documents()] == ["origine.pdf"]


@pytest.mark.grille("A4", "secret_imap_absent")
def test_startup_subprocesses_never_see_the_imap_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    import invoice_ai.doctor as doctor_module
    from tests.test_startup import serve_with

    seen: list[str | None] = []
    real_report = doctor_module.startup_report

    def spy(*args: object, **kwargs: object) -> object:
        seen.append(os.environ.get("INVOICE_AI_IMAP_PASSWORD"))
        return real_report(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(doctor_module, "startup_report", spy)
    monkeypatch.setenv("INVOICE_AI_IMAP_HOST", "imap.pme.test")
    monkeypatch.setenv("INVOICE_AI_IMAP_USER", USER)
    monkeypatch.setenv("INVOICE_AI_IMAP_PASSWORD", PASSWORD)
    code, _ = serve_with(monkeypatch, tmp_path / "s")
    assert code == 0
    assert seen == [None], "Tesseract (startup_report) hériterait du mot de passe"


@pytest.mark.grille("A4", "pieces_jointes_types")
def test_pdf_without_extension_sent_as_octet_stream_is_taken(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    message = mail((PDF, "application/octet-stream", "facture", "attachment"))
    with FakeImap(USER, PASSWORD) as fake:
        fake.add(message)
        assert poller(store, tmp_path, settings(fake)).poll_once() == 1
    [row] = store.documents()
    assert Path(row.path).suffix == ".pdf"
