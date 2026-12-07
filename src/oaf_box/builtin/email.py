# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Email through the broker's mail routes (connection kind ``imap_smtp``; M10 section 3 *Mail
routes*, OpenAgenticFramework#382, ruling P4S-42; built for #668, the fix for #713).

``email.read`` reads a mailbox; ``email.send`` acts, accepts an idempotency key, and reconciles
through ``email.find_sent``; ``email.find_sent`` reads.

**These tools never hold a password.** They reach the connection's two broker routes,
``<connection_id>.mail_read`` and ``<connection_id>.mail_send``, as ordinary HTTP with the broker
token, exactly as the GitHub and Gmail tools reach theirs. The broker is the only process that
opens IMAP or SMTP, verifies the server's TLS certificate, and logs in with the connection's
password; the mail server and the mailboxes are the connection's, never the agent's input. There is
no injected file and no setting naming one.

The four requests are the whole route, and every answer is the broker's own JSON:

* ``GET /mailboxes/<mailbox>/messages?limit=&query=&since=&unseen=&message_id=`` -- summaries,
  newest first;
* ``GET /mailboxes/<mailbox>/messages/<uid>`` -- one message's bytes, read without marking it read;
* ``POST /mailboxes/<mailbox>/messages/<uid>/seen`` -- not used by these tools;
* ``POST /messages`` -- the broker builds the message from ``to``, ``cc``, ``subject``, ``text``
  and ``headers`` and sends it from the connection's own address.

A keyed message carries the key's digest in its ``Message-ID`` (``<oaf-<digest>@oaf.invalid>``),
the one header the route lets a send set for this. ``email.find_sent`` asks the server to search
the whole sent mailbox for that ``Message-ID`` (the list's ``message_id`` key): it answers
``done`` or ``unknown``, **never** ``not_done``. ``email.read``'s ``unseen_only`` is the list's
``unseen`` key, the server's own search: the newest unread across the mailbox. The route
has no ``APPEND``, so no copy is filed by these tools; a server that files what SMTP sends (Gmail
does) makes the reconcile find it, and anywhere else it answers ``unknown``, which is no proof the
message was not sent.

Failures never carry the server's text: a refused login is ``connection.needs_attention``, a
mailbox or message the server does not have ``tool.input_invalid``, a broker refusal its own code.
"""

import json
import re
import urllib.parse
from email import message_from_bytes, policy
from typing import Any

from ._route import Failure, Response, connection_route, key_digest, refused, route_name, send

READ_TEMPLATE = "mail_read"
SEND_TEMPLATE = "mail_send"
SENT_MAILBOX = "Sent"
MAX_BODY_CHARS = 100_000
#: The ``{id}`` segment's character set: a mailbox the route cannot spell is not reachable.
_MAILBOX = re.compile(r"^[A-Za-z0-9_.@-]{1,255}$")
#: A message's bytes as the broker answers them, at most its 10 MiB cap.
MAX_MESSAGE_BYTES = 10 * 1024 * 1024


def _mail_route(template: str) -> str:
    """This tool's route for ``template``, by its full name only: a tool given only the read
    route never sends on it, even though ``connection_route`` answers a lone route for any
    template."""
    base = connection_route(template)
    if not route_name(base).endswith("." + template):
        raise Failure("broker.destination_not_bound", f"this tool has no {template} route bound")
    return base


def message_id(key: str) -> str:
    return f"<oaf-{key_digest(key)}@oaf.invalid>"


def _mailbox(name: str) -> str:
    if _MAILBOX.fullmatch(name) is None or name in (".", "..") or ".." in name:
        raise Failure(
            "tool.input_invalid",
            "the mailbox name is not one the email connection can reach "
            "(letters, digits, '-', '_', '.', '@')",
        )
    return name


def _failure(response: Response, what: str) -> Failure:
    """The failure for an answer that is not the one expected: the broker's code when it refused;
    401 ``connection.needs_attention`` (the server refused the login); 400 and 404
    ``tool.input_invalid``; anything else ``platform.unavailable``."""
    if response.status == 401:
        fallback = "connection.needs_attention"
    elif response.status in (400, 404):
        fallback = "tool.input_invalid"
    else:
        fallback = "platform.unavailable"
    return refused(response, fallback, what)


def _list(
    base: str, mailbox: str, limit: int, *, unseen: bool = False, message_id: str | None = None
) -> list[dict[str, Any]]:
    params = {"limit": str(limit)}
    if unseen:
        params["unseen"] = "true"
    if message_id is not None:
        params["message_id"] = message_id
    path = f"/mailboxes/{mailbox}/messages?{urllib.parse.urlencode(params)}"
    answer = send(base, "GET", path)
    if answer.status != 200:
        raise _failure(answer, "the mailbox could not be listed")
    data = answer.json()
    messages = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(messages, list):
        raise Failure("tool.output_invalid", "the broker's answer is not a message list")
    return [m for m in messages if isinstance(m, dict) and isinstance(m.get("uid"), int)]


def _text(raw: bytes) -> tuple[str, bool]:
    message = message_from_bytes(raw, policy=policy.default)
    part = message.get_body(preferencelist=("plain",)) if message.is_multipart() else message
    body = ""
    if part is not None and part.get_content_type() == "text/plain":
        try:
            body = str(part.get_content()).replace("\r\n", "\n")
        except (LookupError, ValueError):
            body = ""
    return body[:MAX_BODY_CHARS], len(body) > MAX_BODY_CHARS


def _joined(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value or "")


def read(given: dict[str, Any]) -> dict[str, Any]:
    """The newest ``limit`` messages of ``mailbox`` (unread only with ``unseen_only``), newest
    first, without marking them read."""
    base = _mail_route(READ_TEMPLATE)
    mailbox = _mailbox(str(given.get("mailbox", "INBOX")))
    limit = int(given.get("limit", 10))
    # ``unseen_only`` is the server's own UNSEEN search: the newest unread across the mailbox.
    listed = _list(base, mailbox, limit, unseen=bool(given.get("unseen_only")))
    messages = []
    for summary in listed[:limit]:
        uid = summary["uid"]
        answer = send(
            base, "GET", f"/mailboxes/{mailbox}/messages/{uid}", max_bytes=MAX_MESSAGE_BYTES
        )
        if answer.status == 413 or answer.broker_code() == "broker.mail_cap_exceeded":
            body, truncated = "", True
        elif answer.status == 404 and answer.broker_code() is None:
            continue  # a plain not-found: gone between the list and the fetch
        elif answer.status != 200:
            raise _failure(answer, "a message could not be read")
        else:
            body, truncated = _text(answer.body)
        messages.append(
            {
                "uid": uid,
                "message_id": str(summary.get("message_id") or ""),
                "from": _joined(summary.get("from")),
                "to": _joined(summary.get("to")),
                "subject": str(summary.get("subject") or ""),
                "date": str(summary.get("date") or ""),
                "body": body,
                "truncated": truncated,
            }
        )
    return {"messages": messages}


# ------------------------------------------------------------------ send and reconcile


def send_message(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    """Send through the broker's ``mail_send`` route. The broker builds the message and sends it
    from the connection's own address; a keyed send names its ``Message-ID``."""
    base = _mail_route(SEND_TEMPLATE)
    body: dict[str, Any] = {
        "to": list(given["to"]),
        "subject": str(given.get("subject", "")),
        "text": str(given.get("body", "")),
    }
    if given.get("cc"):
        body["cc"] = list(given["cc"])
    if oaf_idempotency_key is not None:
        body["headers"] = {"Message-ID": message_id(oaf_idempotency_key)}
    answer = send(
        base,
        "POST",
        "/messages",
        headers={"Content-Type": "application/json"},
        body=json.dumps(body).encode("utf-8"),
    )
    if answer.status == 400:
        data = answer.json() if answer.body else {}
        if isinstance(data, dict) and data.get("refused"):
            raise Failure("tool.input_invalid", "the mail server refused every recipient")
    if answer.status != 200:
        raise _failure(answer, "the message could not be sent")
    data = answer.json()
    if not isinstance(data, dict) or not isinstance(data.get("message_id"), str):
        raise Failure("tool.output_invalid", "the broker's answer names no message")
    result: dict[str, Any] = {"message_id": data["message_id"]}
    refused_to = data.get("refused")
    if isinstance(refused_to, list) and refused_to:
        result["refused"] = sorted(str(r) for r in refused_to)
    return result


def find_sent(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    """``email.send``'s reconcile check, on its own input: ``done`` with the send's result when
    the sent mailbox holds a message with the key's ``Message-ID``; ``unknown`` otherwise, never
    ``not_done``."""
    if oaf_idempotency_key is None:
        return {"outcome": "unknown"}
    wanted = message_id(oaf_idempotency_key)
    try:
        base = _mail_route(READ_TEMPLATE)
        # The server searches the whole sent mailbox for the key's Message-ID.
        listed = _list(base, SENT_MAILBOX, 5, message_id=wanted)
    except Failure:
        return {"outcome": "unknown"}
    if any(str(m.get("message_id", "")).strip() == wanted for m in listed):
        return {"outcome": "done", "result": {"message_id": wanted}}
    return {"outcome": "unknown"}
