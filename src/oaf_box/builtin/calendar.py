# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Google Calendar through its REST API (kind ``google_calendar``; template ``calendar_api``).

``calendar.list_events`` reads; ``calendar.create_event`` acts and accepts an idempotency key:
the event's id is **derived from the key** (``event_id``), so a second create with the same key
is refused by Google as a duplicate id (409), which the tool answers with the existing event.
``calendar.get_event`` reconciles it: the event under the derived id, or ``not_done`` when there
is none.
"""

import base64
import json
import urllib.parse
from datetime import date, timedelta
from typing import Any

from ._route import Failure, Response, connection_route, key_digest, send, service_failure

TEMPLATE = "calendar_api"
_API = "/calendar/v3/calendars"


def event_id(key: str) -> str:
    """Google's event id alphabet is base32hex (``0-9a-v``), 5 to 1024 characters."""
    digest = bytes.fromhex(key_digest(key, 40))
    return "oaf" + base64.b32hexencode(digest).decode("ascii").lower().rstrip("=")


def _calendar(given: dict[str, Any]) -> str:
    return urllib.parse.quote(str(given.get("calendar_id", "primary")), safe="")


def _object(answer: Response) -> dict[str, Any]:
    data = answer.json()
    if not isinstance(data, dict):
        raise Failure("tool.output_invalid", "Calendar did not answer an object")
    return data


def bound(value: str, *, end: bool) -> str:
    """A ``timeMin`` / ``timeMax`` bound as RFC 3339, which Google requires: a date alone is the
    start of that day in UTC, or for an upper bound the start of the next day (``timeMax`` is
    exclusive, so the whole day is included); a date-time is passed as given."""
    if len(value) != 10:
        return value
    day = date.fromisoformat(value) + timedelta(days=1 if end else 0)
    return f"{day.isoformat()}T00:00:00Z"


def _when(value: str) -> dict[str, str]:
    return {"date": value} if len(value) == 10 else {"dateTime": value}


def _summary(event: dict[str, Any]) -> dict[str, Any]:
    def when(side: Any) -> str:
        side = side if isinstance(side, dict) else {}
        return str(side.get("dateTime") or side.get("date") or "")

    return {
        "id": str(event.get("id", "")),
        "summary": str(event.get("summary", "")),
        "status": str(event.get("status", "")),
        "start": when(event.get("start")),
        "end": when(event.get("end")),
        "html_link": str(event.get("htmlLink", "")),
    }


def list_events(given: dict[str, Any]) -> dict[str, Any]:
    params = {
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": int(given.get("max_results", 50)),
    }
    for name, wire, end in (("time_min", "timeMin", False), ("time_max", "timeMax", True)):
        if given.get(name):
            try:
                params[wire] = bound(str(given[name]), end=end)
            except ValueError:
                raise Failure("tool.input_invalid", f"{name} is not a real date") from None
    path = f"{_API}/{_calendar(given)}/events?{urllib.parse.urlencode(params)}"
    answer = send(connection_route(TEMPLATE), "GET", path)
    if answer.status != 200:
        raise service_failure(answer, "Calendar did not list the events")
    items = _object(answer).get("items") or []
    return {"events": [_summary(e) for e in items if isinstance(e, dict)]}


def _get(given: dict[str, Any], ident: str) -> Response:
    path = f"{_API}/{_calendar(given)}/events/{urllib.parse.quote(ident, safe='')}"
    return send(connection_route(TEMPLATE), "GET", path)


def create_event(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {
        "summary": str(given["summary"]),
        "start": _when(str(given["start"])),
        "end": _when(str(given["end"])),
    }
    for name in ("description", "location"):
        if given.get(name):
            event[name] = str(given[name])
    if given.get("attendees"):
        event["attendees"] = [{"email": str(a)} for a in given["attendees"]]
    if oaf_idempotency_key is not None:
        event["id"] = event_id(oaf_idempotency_key)
    answer = send(
        connection_route(TEMPLATE),
        "POST",
        f"{_API}/{_calendar(given)}/events",
        headers={"Content-Type": "application/json"},
        body=json.dumps(event).encode("utf-8"),
    )
    if answer.status == 409 and oaf_idempotency_key is not None:
        # The derived id exists: this key's event was created before. Answer with it.
        answer = _get(given, event["id"])
    if answer.status != 200:
        raise service_failure(answer, "Calendar did not create the event")
    return _summary(_object(answer))


def get_event(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    """Reconcile ``calendar.create_event`` on its own input: ``done`` with the event under the
    key's derived id, ``not_done`` when Google has none (404), ``unknown`` otherwise."""
    if oaf_idempotency_key is None:
        return {"outcome": "unknown"}
    try:
        answer = _get(given, event_id(oaf_idempotency_key))
        if answer.status == 404 and answer.broker_code() is None:
            return {"outcome": "not_done"}
        if answer.status != 200:
            return {"outcome": "unknown"}
        return {"outcome": "done", "result": _summary(_object(answer))}
    except Failure:
        return {"outcome": "unknown"}
