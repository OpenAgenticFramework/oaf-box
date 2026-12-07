# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A fake IMAP and SMTP server pair over TLS for the email tools' tests.

Each serves the small part of its protocol the tools use (IMAP: CAPABILITY, LOGIN, SELECT/EXAMINE,
UID SEARCH, UID FETCH, APPEND, LOGOUT; SMTP: EHLO, AUTH PLAIN, MAIL, RCPT, DATA, QUIT) on
``localhost`` with a certificate from a CA made for the test session. A tool trusts that CA only
when the test points ``SSL_CERT_FILE`` at it, so the default is a certificate the tool must
refuse. Every login, command and delivered message is kept for assertions.
"""

import base64
import datetime
import re
import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

USERNAME = "agent@example.test"
#: A planted password: never a credential.
PASSWORD = "planted-imap-password-0123456789"


def make_ca(directory: Path) -> tuple[Path, Path, Path]:
    """A CA certificate and a ``localhost`` server certificate and key it signed."""
    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "oaf test mail CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    server = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path, cert_path, key_path = (
        directory / "ca.pem",
        directory / "server.pem",
        directory / "server.key",
    )
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(server.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


@dataclass
class MailServer:
    """What both fakes share: mailboxes, the logins they saw, and SMTP deliveries."""

    mailboxes: dict[str, list[bytes]] = field(default_factory=lambda: {"INBOX": [], "Sent": []})
    logins: list[tuple[str, str, str]] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    delivered: list[tuple[str, list[str], bytes]] = field(default_factory=list)
    seen: set[tuple[str, int]] = field(default_factory=set)
    refuse_recipients: set[str] = field(default_factory=set)
    imap_port: int = 0
    smtp_port: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def sessions(self) -> int:
        return len(self.logins)


# ------------------------------------------------------------------ IMAP


class _Lines:
    def __init__(self, conn: ssl.SSLSocket) -> None:
        self.conn = conn
        self.buffer = b""

    def line(self) -> bytes | None:
        while b"\r\n" not in self.buffer:
            chunk = self.conn.recv(65536)
            if not chunk:
                return None
            self.buffer += chunk
        line, _, self.buffer = self.buffer.partition(b"\r\n")
        return line

    def exactly(self, size: int) -> bytes:
        while len(self.buffer) < size:
            chunk = self.conn.recv(65536)
            if not chunk:
                break
            self.buffer += chunk
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def send(self, data: bytes) -> None:
        self.conn.sendall(data)


_TOKEN = re.compile(rb'"((?:[^"\\]|\\.)*)"|(\S+)')


def _tokens(text: bytes) -> list[str]:
    """IMAP arguments: a quoted string unquoted, an atom as it is."""
    return [
        (m.group(1) if m.group(1) is not None else m.group(2)).decode()
        for m in _TOKEN.finditer(text)
    ]


def _imap_session(server: MailServer, conn: ssl.SSLSocket) -> None:
    io = _Lines(conn)
    io.send(b"* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN] fake IMAP ready\r\n")
    selected: str | None = None
    authed = False
    while (line := io.line()) is not None:
        literal = re.search(rb"\{(\d+)\}$", line)
        body = b""
        if literal:
            io.send(b"+ go ahead\r\n")
            body = io.exactly(int(literal.group(1)))
            io.line()  # the rest of the command line
            line = line[: literal.start()].rstrip()
        parts = _tokens(line)
        if len(parts) < 2:
            continue
        tag, verb, args = parts[0], parts[1].upper(), parts[2:]
        with server.lock:
            server.commands.append(" ".join([verb, *args]) if verb != "LOGIN" else "LOGIN")
        reply = tag.encode()
        if verb == "CAPABILITY":
            io.send(b"* CAPABILITY IMAP4rev1 AUTH=PLAIN\r\n" + reply + b" OK done\r\n")
        elif verb == "LOGIN":
            user, password = (args + ["", ""])[:2]
            with server.lock:
                server.logins.append(("imap", user, password))
            if (user, password) == (USERNAME, PASSWORD):
                authed = True
                io.send(reply + b" OK logged in\r\n")
            else:
                io.send(reply + b" NO [AUTHENTICATIONFAILED] user agent@example.test refused\r\n")
        elif verb == "LOGOUT":
            io.send(b"* BYE\r\n" + reply + b" OK bye\r\n")
            return
        elif not authed:
            io.send(reply + b" NO log in first\r\n")
        elif verb in ("SELECT", "EXAMINE"):
            name = args[0] if args else ""
            if name not in server.mailboxes:
                io.send(reply + b" NO no such mailbox\r\n")
                continue
            selected = name
            count = len(server.mailboxes[name])
            io.send(f"* {count} EXISTS\r\n".encode() + reply + b" OK [READ-ONLY] selected\r\n")
        elif verb == "UID" and args and selected is not None:
            _uid(server, io, reply, selected, args[0].upper(), args[1:])
        elif verb == "APPEND":
            name = args[0] if args else ""
            if name not in server.mailboxes:
                io.send(reply + b" NO [TRYCREATE] no such mailbox\r\n")
                continue
            with server.lock:
                server.mailboxes[name].append(body)
            io.send(reply + b" OK appended\r\n")
        else:
            io.send(reply + b" BAD unknown command\r\n")


def _uid(
    server: MailServer, io: _Lines, reply: bytes, mailbox: str, verb: str, args: list[str]
) -> None:
    messages = server.mailboxes[mailbox]
    if verb == "SEARCH":
        uids = list(range(1, len(messages) + 1))
        if args[:1] == ["UNSEEN"]:
            uids = [u for u in uids if (mailbox, u) not in server.seen]
        elif args[:1] == ["HEADER"] and len(args) >= 3:
            name, wanted = args[1].lower(), args[2]
            uids = [u for u in uids if _header(messages[u - 1], name) == wanted]
        io.send(f"* SEARCH {' '.join(map(str, uids))}\r\n".encode() + reply + b" OK done\r\n")
    elif verb == "FETCH" and args:
        uid = int(args[0])
        if 1 <= uid <= len(messages):
            raw = messages[uid - 1]
            io.send(f"* {uid} FETCH (UID {uid} BODY[] {{{len(raw)}}}\r\n".encode() + raw + b")\r\n")
        io.send(reply + b" OK fetched\r\n")
    else:
        io.send(reply + b" BAD unknown UID command\r\n")


def _header(raw: bytes, name: str) -> str:
    head = raw.split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace")
    for line in head.split("\r\n"):
        key, _, value = line.partition(":")
        if key.strip().lower() == name:
            return value.strip()
    return ""


# ------------------------------------------------------------------ SMTP


def _smtp_session(server: MailServer, conn: ssl.SSLSocket) -> None:
    io = _Lines(conn)
    io.send(b"220 localhost fake ESMTP\r\n")
    authed = False
    sender = ""
    recipients: list[str] = []
    while (line := io.line()) is not None:
        verb = line.split(b" ", 1)[0].upper()
        if verb in (b"EHLO", b"HELO"):
            io.send(b"250-localhost\r\n250-AUTH PLAIN\r\n250 8BITMIME\r\n")
        elif verb == b"AUTH":
            parts = line.split()
            raw = base64.b64decode(parts[2]) if len(parts) > 2 else b""
            _, user, password = (raw.split(b"\x00") + [b"", b""])[:3]
            with server.lock:
                server.logins.append(("smtp", user.decode(), password.decode()))
            if (user.decode(), password.decode()) == (USERNAME, PASSWORD):
                authed = True
                io.send(b"235 ok\r\n")
            else:
                io.send(b"535 5.7.8 agent@example.test: bad credentials\r\n")
        elif verb == b"MAIL":
            sender = line.decode().split(":", 1)[1].strip().strip("<>").split(">")[0]
            io.send(b"250 ok\r\n" if authed else b"530 auth first\r\n")
        elif verb == b"RCPT":
            to = line.decode().split(":", 1)[1].strip().strip("<>").split(">")[0]
            if to in server.refuse_recipients:
                io.send(b"550 no such user\r\n")
            else:
                recipients.append(to)
                io.send(b"250 ok\r\n")
        elif verb == b"DATA":
            io.send(b"354 go\r\n")
            data = b""
            while (part := io.line()) is not None and part != b".":
                data += (part[1:] if part.startswith(b"..") else part) + b"\r\n"
            with server.lock:
                server.delivered.append((sender, list(recipients), data))
            recipients = []
            io.send(b"250 queued\r\n")
        elif verb == b"QUIT":
            io.send(b"221 bye\r\n")
            return
        else:
            io.send(b"250 ok\r\n")


# ------------------------------------------------------------------ serving


def _serve(listener: socket.socket, context: ssl.SSLContext, handle, server: MailServer) -> None:  # type: ignore[no-untyped-def]
    while True:
        try:
            raw, _ = listener.accept()
        except OSError:
            return

        def run(raw: socket.socket = raw) -> None:
            try:
                with context.wrap_socket(raw, server_side=True) as conn:
                    conn.settimeout(10)
                    handle(server, conn)
            except (OSError, ssl.SSLError):
                pass

        threading.Thread(target=run, daemon=True).start()


@contextmanager
def serving(cert: Path, key: Path) -> Iterator[MailServer]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = MailServer()
    listeners = []
    for handle, attr in ((_imap_session, "imap_port"), (_smtp_session, "smtp_port")):
        listener = socket.create_server(("127.0.0.1", 0))
        setattr(server, attr, listener.getsockname()[1])
        listeners.append(listener)
        threading.Thread(
            target=_serve, args=(listener, context, handle, server), daemon=True
        ).start()
    try:
        yield server
    finally:
        for listener in listeners:
            listener.close()
