"""Faux serveur IMAP local pour les tests de réception (GRILLE.md, A4).

Un vrai serveur TCP sur 127.0.0.1, port libre choisi par le système, qui parle le sous-ensemble
d'IMAP4rev1 dont `invoice_ai.reception` se sert : CAPABILITY, STARTTLS, LOGIN, AUTHENTICATE PLAIN,
SELECT/EXAMINE, UID SEARCH, UID FETCH, LOGOUT. Trois modes :

- `tls` : TLS dès la connexion (IMAPS), certificat de `tests/fixtures/imap_tls/` signé par une
  autorité de test que seul le client configuré avec `ca.pem` reconnaît ;
- `starttls` : connexion en clair, puis STARTTLS (proposé ou non, selon `offer_starttls`) ;
- `plain` : jamais de TLS, pour prouver que le client refuse de lui parler.

Le serveur garde tout ce qu'il a reçu (`received`, en clair côté serveur) et chaque connexion
réussie (`logins`, avec l'état TLS à ce moment) : les tests vérifient qu'un mot de passe n'est
jamais parti en clair. Aucun vrai compte, aucun réseau extérieur.
"""

from __future__ import annotations

import base64
import re
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

QUOTED = r'"(?:[^"\\]|\\.)*"'


def _make_test_pki() -> Path:
    """Autorité et certificat de serveur de test (localhost, 127.0.0.1) créés à la volée par
    openssl dans un dossier temporaire : aucune clé privée n'est commitée dans le dépôt."""
    folder = Path(tempfile.mkdtemp(prefix="imap-tls-"))

    def openssl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=folder, check=True, capture_output=True)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj",
            "/CN=invoice-ai test CA", "-keyout", "ca.key", "-out", "ca.pem")  # fmt: skip
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
            "-keyout", "server.key", "-out", "server.csr")  # fmt: skip
    (folder / "san.cnf").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\n", encoding="ascii")
    openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-days", "2", "-extfile", "san.cnf", "-out", "server.pem")  # fmt: skip
    return folder


TLS_DIR = _make_test_pki()
CA_FILE = TLS_DIR / "ca.pem"


def unquote(token: str) -> str:
    if token.startswith('"'):
        return re.sub(r"\\(.)", r"\1", token[1:-1])
    return token


@dataclass
class FakeImap:
    user: str
    password: str
    mode: str = "tls"
    offer_starttls: bool = True
    auth_plain: bool = True
    uidvalidity: int = 1
    messages: dict[int, bytes] = field(default_factory=dict)
    received: bytearray = field(default_factory=bytearray)
    logins: list[tuple[str, bool]] = field(default_factory=list)
    fetched: list[int] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    connections: int = 0
    _server: Any = None
    _next_uid: int = 1

    def add(self, message: bytes) -> int:
        uid = self._next_uid
        self._next_uid += 1
        self.messages[uid] = message
        return uid

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def __enter__(self) -> FakeImap:
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                fake.connections += 1
                fake._session(self.request)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    # --- Une session ------------------------------------------------------------------------

    def _server_context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(TLS_DIR / "server.pem", TLS_DIR / "server.key")
        return context

    def _session(self, sock: socket.socket) -> None:
        sock.settimeout(10)
        tls = False
        try:
            if self.mode == "tls":
                sock = self._server_context().wrap_socket(sock, server_side=True)
                tls = True
            reader = sock.makefile("rb")
            self._send(sock, b"* OK fake IMAP ready\r\n")
            while True:
                line = reader.readline(1 << 20)
                if not line:
                    return
                self.received.extend(line)
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                self.commands.append(text if "LOGIN" not in text.upper() else "LOGIN ...")
                tag, _, rest = text.partition(" ")
                verb, _, args = rest.partition(" ")
                verb = verb.upper()
                if verb == "STARTTLS" and self.mode == "starttls" and self.offer_starttls:
                    self._send(sock, f"{tag} OK begin TLS\r\n".encode())
                    sock = self._server_context().wrap_socket(sock, server_side=True)
                    reader = sock.makefile("rb")
                    tls = True
                    continue
                if verb == "AUTHENTICATE" and args.upper() == "PLAIN" and self.auth_plain:
                    self._send(sock, b"+ \r\n")
                    answer = reader.readline(1 << 20)
                    self.received.extend(answer)
                    parts = base64.b64decode(answer.strip()).decode("utf-8").split("\0")
                    self._login(sock, tag, parts[1], parts[2], tls)
                    continue
                if verb == "LOGOUT":
                    self._send(sock, f"* BYE\r\n{tag} OK bye\r\n".encode())
                    return
                self._command(sock, tag, verb, args, tls)
        except (OSError, ssl.SSLError, ValueError):
            return
        finally:
            sock.close()

    def _send(self, sock: socket.socket, data: bytes) -> None:
        sock.sendall(data)

    def _capabilities(self, tls: bool) -> str:
        caps = ["IMAP4rev1"]
        if self.mode == "starttls" and self.offer_starttls and not tls:
            caps.append("STARTTLS")
        if self.auth_plain:
            caps.append("AUTH=PLAIN")
        return " ".join(caps)

    def _login(self, sock: socket.socket, tag: str, user: str, password: str, tls: bool) -> None:
        if user == self.user and password == self.password:
            self.logins.append((user, tls))
            self._send(sock, f"{tag} OK logged in\r\n".encode())
        else:
            # Comme certains serveurs réels, la réponse recopie ce qu'elle a reçu.
            self._send(sock, f"{tag} NO [AUTHENTICATIONFAILED] refused {password}\r\n".encode())

    def _command(self, sock: socket.socket, tag: str, verb: str, args: str, tls: bool) -> None:
        if verb == "CAPABILITY":
            self._send(
                sock, f"* CAPABILITY {self._capabilities(tls)}\r\n{tag} OK done\r\n".encode()
            )
        elif verb == "LOGIN":
            match = re.fullmatch(rf"({QUOTED}|\S+) ({QUOTED}|\S+)", args)
            if match is None:
                self._send(sock, f"{tag} BAD syntax\r\n".encode())
                return
            self._login(sock, tag, unquote(match[1]), unquote(match[2]), tls)
        elif verb in ("SELECT", "EXAMINE"):
            mode = "READ-ONLY" if verb == "EXAMINE" else "READ-WRITE"
            self._send(
                sock,
                (
                    f"* {len(self.messages)} EXISTS\r\n"
                    f"* OK [UIDVALIDITY {self.uidvalidity}] ok\r\n"
                    f"{tag} OK [{mode}] done\r\n"
                ).encode(),
            )
        elif verb == "UID":
            self._uid(sock, tag, args)
        else:
            self._send(sock, f"{tag} OK done\r\n".encode())

    def _uid(self, sock: socket.socket, tag: str, args: str) -> None:
        sub, _, rest = args.partition(" ")
        uids = sorted(self.messages)
        if sub.upper() == "SEARCH":
            match = re.search(r"UID (\d+):\*", rest, re.IGNORECASE)
            low = int(match[1]) if match else 1
            found = [u for u in uids if u >= low]
            if not found and uids:
                found = [uids[-1]]  # « n:* » rend toujours le dernier message (RFC 3501)
            self._send(sock, f"* SEARCH {' '.join(map(str, found))}\r\n{tag} OK done\r\n".encode())
            return
        if sub.upper() == "FETCH":
            number, _, what = rest.partition(" ")
            uid = int(number)
            if uid not in self.messages:
                self._send(sock, f"{tag} OK done\r\n".encode())
                return
            seq = uids.index(uid) + 1
            body = self.messages[uid]
            if "RFC822.SIZE" in what.upper():
                line = f"* {seq} FETCH (UID {uid} RFC822.SIZE {len(body)})\r\n"
                self._send(sock, line.encode())
            else:
                self.fetched.append(uid)
                head = f"* {seq} FETCH (UID {uid} BODY[] {{{len(body)}}}\r\n".encode()
                self._send(sock, head + body + b")\r\n")
            self._send(sock, f"{tag} OK done\r\n".encode())
            return
        self._send(sock, f"{tag} NO unsupported\r\n".encode())
