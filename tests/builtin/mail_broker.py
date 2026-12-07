# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The broker's side of the mail routes, for the email tools' tests (OpenAgenticFramework#668).

It answers the four requests of M10 section 3 *Mail routes* in the runner broker's answer shapes,
and to do so it logs in to the real IMAP and SMTP servers of ``tests.builtin.mail`` over verified
TLS **from the test process**, with the password it alone holds. The tool's process gets the route
and the broker token, and nothing else: that is what the tests around this prove.

It is not the runner's broker (that one is tested against its own servers in ``oaf-runner``); it
keeps the four paths, the mailbox list, the answer shapes and the refusal codes the tools read.
"""

import imaplib
import json
import re
import smtplib
import ssl
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid
from pathlib import Path

from tests.builtin import mail

MAILBOXES = ("INBOX", "Sent")
Answered = tuple[int, bytes, dict[str, str]]
#: Called while the tool waits on each mail request, so a test can look at the tool's process.
Probe = Callable[[], None]


def _named(header: str) -> list[str]:
    return [f"{name} <{address}>" if name else address for name, address in getaddresses([header])]


def _json(status: int, payload: object) -> Answered:
    return status, json.dumps(payload).encode(), {"Content-Type": "application/json"}


def _refused(status: int, code: str) -> Answered:
    return _json(status, {"error": {"code": code, "message": "refused"}})


@dataclass
class MailRoutes:
    server: mail.MailServer
    ca: Path
    password: str = mail.PASSWORD
    #: Gmail files what SMTP sends in the sent mailbox; most servers do not.
    files_sent: bool = True
    probes: list[Probe] = field(default_factory=list)
    #: Answer the next fetches with this broker refusal instead of the message (status, code).
    refuse_fetch: tuple[int, str] | None = None
    requests: list[tuple[str, str, str]] = field(default_factory=list)
    lists: list[dict[str, object]] = field(default_factory=list)

    def _tls(self) -> ssl.SSLContext:
        return ssl.create_default_context(cafile=str(self.ca))

    def answer(self, template: str, method: str, path: str, query: str, body: bytes) -> Answered:
        self.requests.append((template, method, path))
        for probe in self.probes:
            probe()
        if template == "mail_send":
            if (method, path) != ("POST", "/messages"):
                return _refused(403, "broker.path_refused")
            return self._send(body)
        match = re.fullmatch(r"/mailboxes/([A-Za-z0-9_.@-]+)/messages(?:/([1-9][0-9]*))?", path)
        if match is None or method != "GET":
            return _refused(403, "broker.path_refused")
        mailbox, uid = match.group(1), match.group(2)
        if mailbox not in MAILBOXES:
            return _refused(403, "broker.path_refused")
        params = dict(urllib.parse.parse_qsl(query))
        if uid is None:
            return self._list(
                mailbox,
                int(params.get("limit", "20")),
                params.get("query"),
                unseen=params.get("unseen") == "true",
                message_id=params.get("message_id"),
            )
        return self._fetch(mailbox, int(uid))

    def _imap(self) -> imaplib.IMAP4_SSL | None:
        client = imaplib.IMAP4_SSL("localhost", self.server.imap_port, ssl_context=self._tls())
        try:
            client.login(mail.USERNAME, self.password)
        except imaplib.IMAP4.error:
            client.logout()
            return None
        return client

    def _raw(self, client: imaplib.IMAP4, uid: int) -> bytes | None:
        _, data = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
        for part in data:
            if isinstance(part, tuple) and isinstance(part[1], bytes):
                return part[1]
        return None

    def _list(
        self,
        mailbox: str,
        limit: int,
        query: str | None,
        *,
        unseen: bool = False,
        message_id: str | None = None,
    ) -> Answered:
        self.lists.append(
            {"mailbox": mailbox, "limit": limit, "unseen": unseen, "message_id": message_id}
        )
        client = self._imap()
        if client is None:
            return _json(401, {})
        try:
            status, _ = client.select(f'"{mailbox}"', readonly=True)
            if status != "OK":
                return _json(404, {})
            _, data = client.uid("SEARCH", "ALL")
            uids = sorted((int(u) for u in data[0].split()), reverse=True)
            found = []
            for uid in uids:
                raw = self._raw(client, uid)
                if raw is None:
                    continue
                message = message_from_bytes(raw, policy=policy.default)
                subject, sender = str(message["Subject"] or ""), str(message["From"] or "")
                if query is not None and query not in subject and query not in sender:
                    continue
                if unseen and (mailbox, uid) in self.server.seen:
                    continue
                if message_id is not None and str(message["Message-ID"] or "") != message_id:
                    continue
                found.append(
                    {
                        "uid": uid,
                        "internal_date": "",
                        "size": len(raw),
                        "flags": ["\\Seen"] if (mailbox, uid) in self.server.seen else [],
                        "date": str(message["Date"] or ""),
                        "subject": subject,
                        # As the runner's broker answers them: "Name <address>" when the
                        # envelope carries a name, the bare address otherwise.
                        "from": _named(sender),
                        "to": _named(str(message["To"] or "")),
                        "cc": [],
                        "in_reply_to": "",
                        "message_id": str(message["Message-ID"] or ""),
                    }
                )
                if len(found) == limit:
                    break
            return _json(200, {"messages": found})
        finally:
            client.logout()

    def _fetch(self, mailbox: str, uid: int) -> Answered:
        if self.refuse_fetch is not None:
            return _refused(*self.refuse_fetch)
        client = self._imap()
        if client is None:
            return _json(401, {})
        try:
            client.select(f'"{mailbox}"', readonly=True)
            raw = self._raw(client, uid)
        finally:
            client.logout()
        if raw is None:
            return _json(404, {})
        return 200, raw, {"Content-Type": "message/rfc822"}

    def _send(self, body: bytes) -> Answered:
        given = json.loads(body)
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = mail.USERNAME  # the connection's own address, never the body's
        message["To"] = ", ".join(given["to"])
        if given.get("cc"):
            message["Cc"] = ", ".join(given["cc"])
        message["Subject"] = given["subject"]
        message["Date"] = formatdate(usegmt=True)
        message_id = (given.get("headers") or {}).get("Message-ID") or make_msgid(
            domain="example.test"
        )
        message["Message-ID"] = message_id
        message.set_content(given["text"])
        with smtplib.SMTP_SSL("localhost", self.server.smtp_port, context=self._tls()) as smtp:
            try:
                smtp.login(mail.USERNAME, self.password)
            except smtplib.SMTPAuthenticationError:
                return _json(401, {})
            refused = smtp.send_message(message)
        if self.files_sent:
            with self.server.lock:
                self.server.mailboxes["Sent"].append(message.as_bytes())
        return _json(200, {"message_id": message_id, "refused": sorted(refused)})
