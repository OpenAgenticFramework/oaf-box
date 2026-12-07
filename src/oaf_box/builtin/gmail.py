# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Gmail through its REST API (connection kind ``gmail``; route template ``gmail_api``).

``gmail.search`` and ``gmail.read`` read; ``gmail.send`` acts, accepts an idempotency key, and
reconciles through ``gmail.find_sent``. A keyed message carries the key's digest twice: as the
header ``X-OAF-Idempotency-Key`` and in its ``Message-ID`` (``<oaf-<digest>@oaf.invalid>``), so
``gmail.find_sent`` finds it with Gmail's ``rfc822msgid:`` search and confirms it by the header; it
answers ``done`` or ``unknown``, never ``not_done``.
"""

import base64
import json
import urllib.parse
from email.message import EmailMessage
from typing import Any

from ._route import Failure, Response, connection_route, key_digest, send, service_failure, text

TEMPLATE = "gmail_api"
IDEMPOTENCY_HEADER = "X-OAF-Idempotency-Key"
MAX_BODY_CHARS = 100_000
_API = "/gmail/v1/users/me"


def _get(path: str) -> Response:
    answer = send(connection_route(TEMPLATE), "GET", path)
    if answer.status != 200:
        raise service_failure(answer, "Gmail did not answer the read")
    return answer


def _object(answer: Response) -> dict[str, Any]:
    data = answer.json()
    if not isinstance(data, dict):
        raise Failure("tool.output_invalid", "Gmail did not answer an object")
    return data


def message_id(key: str) -> str:
    return f"<oaf-{key_digest(key)}@oaf.invalid>"


def search(given: dict[str, Any]) -> dict[str, Any]:
    query = urllib.parse.urlencode(
        {"q": str(given["query"]), "maxResults": int(given.get("max_results", 20))}
    )
    data = _object(_get(f"{_API}/messages?{query}"))
    listed = data.get("messages") or []
    return {
        "messages": [
            {"id": str(m.get("id", "")), "thread_id": str(m.get("threadId", ""))}
            for m in listed
            if isinstance(m, dict)
        ]
    }


def _plain(part: dict[str, Any]) -> str:
    """The first ``text/plain`` body of a message payload, decoded."""
    if part.get("mimeType") == "text/plain":
        data = (part.get("body") or {}).get("data")
        if isinstance(data, str):
            return text(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
    for child in part.get("parts") or []:
        if isinstance(child, dict) and (found := _plain(child)):
            return found
    return ""


def _payload(message: dict[str, Any]) -> dict[str, Any]:
    payload = message.get("payload")
    return payload if isinstance(payload, dict) else {}


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    return {
        str(h.get("name", "")).lower(): str(h.get("value", ""))
        for h in payload.get("headers") or []
        if isinstance(h, dict)
    }


def read(given: dict[str, Any]) -> dict[str, Any]:
    ident = urllib.parse.quote(str(given["id"]), safe="")
    data = _object(_get(f"{_API}/messages/{ident}?format=full"))
    payload = _payload(data)
    headers = _headers(payload)
    body = _plain(payload)
    return {
        "id": str(data.get("id", "")),
        "thread_id": str(data.get("threadId", "")),
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "subject": headers.get("subject", ""),
        "date": headers.get("date", ""),
        "snippet": str(data.get("snippet", "")),
        "body": body[:MAX_BODY_CHARS],
        "truncated": len(body) > MAX_BODY_CHARS,
    }


def _mime(given: dict[str, Any], key: str | None) -> bytes:
    message = EmailMessage()
    message["To"] = ", ".join(given["to"])
    if given.get("cc"):
        message["Cc"] = ", ".join(given["cc"])
    message["Subject"] = str(given["subject"])
    if key is not None:
        message[IDEMPOTENCY_HEADER] = key_digest(key)
        message["Message-ID"] = message_id(key)
    message.set_content(str(given["body"]))
    return message.as_bytes()


def send_message(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    raw = base64.urlsafe_b64encode(_mime(given, oaf_idempotency_key)).decode("ascii")
    answer = send(
        connection_route(TEMPLATE),
        "POST",
        f"{_API}/messages/send",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"raw": raw}).encode("utf-8"),
    )
    if answer.status != 200:
        raise service_failure(answer, "Gmail did not send the message")
    data = _object(answer)
    return {"id": str(data.get("id", "")), "thread_id": str(data.get("threadId", ""))}


def find_sent(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    """Reconcile ``gmail.send``: ``done`` with the sent message when exactly one sent message
    carries the key's Message-ID and header; ``unknown`` otherwise. **Never ``not_done``**: Gmail's
    search is not proof of absence (its index lags a send, and Gmail may rewrite a supplied
    Message-ID), so finding nothing says nothing, and only a person may decide to send again."""
    if oaf_idempotency_key is None:
        return {"outcome": "unknown"}
    query = urllib.parse.urlencode(
        {"q": f"in:sent rfc822msgid:{message_id(oaf_idempotency_key)[1:-1]}", "maxResults": 5}
    )
    try:
        listed = _object(_get(f"{_API}/messages?{query}")).get("messages") or []
        found = []
        for entry in listed:
            ident = urllib.parse.quote(str(entry.get("id", "")), safe="")
            meta = _object(
                _get(
                    f"{_API}/messages/{ident}?format=metadata&metadataHeaders={IDEMPOTENCY_HEADER}"
                )
            )
            mark = _headers(_payload(meta)).get(IDEMPOTENCY_HEADER.lower())
            if mark == key_digest(oaf_idempotency_key):
                found.append(meta)
    except Failure:
        return {"outcome": "unknown"}
    if len(found) != 1:
        return {"outcome": "unknown"}
    sent = found[0]
    result = {"id": str(sent.get("id", "")), "thread_id": str(sent.get("threadId", ""))}
    return {"outcome": "done", "result": result}
