# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Google Calendar: list, create under the key's derived id, and reconcile by that id."""

import json

from oaf_kernel.contracts.m05_tools import ToolCall

from oaf_box.builtin import calendar
from tests.builtin.broker import Answer
from tests.builtin.conftest import Box
from tests.builtin.upstream import CALENDAR, EVENT_ID, KEY, event

CREATE = {"summary": "Planning", "start": "2026-11-20T15:00:00Z", "end": "2026-11-20T15:30:00Z"}
_EVENTS = "/calendar/v3/calendars/primary/events"


def test_the_derived_event_id_is_valid_for_google_and_stable() -> None:
    ident = calendar.event_id(KEY)
    assert ident == calendar.event_id(KEY) != calendar.event_id(KEY + "x")
    assert 5 <= len(ident) <= 1024 and set(ident) <= set("0123456789abcdefghijklmnopqrstuv")


async def test_date_only_bounds_become_rfc3339_whole_days(box: Box) -> None:
    """Google needs RFC 3339 for timeMin and timeMax: a date is that day's start in UTC, and an
    upper date includes the whole day (timeMax is exclusive)."""
    query = {
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": "50",
        "timeMin": "2026-11-18T00:00:00Z",
        "timeMax": "2026-11-20T00:00:00Z",
    }
    box.broker.route(CALENDAR, [Answer("GET", _EVENTS, query=query, body={"items": []})])
    result = await box.call(
        "calendar.list_events", {"time_min": "2026-11-18", "time_max": "2026-11-19"}
    )
    assert result.output == {"events": []}, result.error
    unreal = await box.call("calendar.list_events", {"time_min": "2026-02-30"})
    assert unreal.error is not None and unreal.error.code == "tool.input_invalid"


async def test_create_posts_the_derived_id(box: Box) -> None:
    result = await box.call("calendar.create_event", CREATE, KEY)
    assert result.output is not None and result.output["id"] == EVENT_ID
    posted = json.loads(box.broker.seen[-1].body)
    assert posted["id"] == EVENT_ID and posted["start"] == {"dateTime": CREATE["start"]}


async def test_a_second_create_with_the_same_key_answers_the_existing_event(box: Box) -> None:
    box.broker.routes[CALENDAR] = [
        Answer("POST", _EVENTS, status=409, body={"error": {"code": 409, "message": "dup"}}),
        Answer("GET", f"{_EVENTS}/{EVENT_ID}", body=event(EVENT_ID)),
    ]
    result = await box.call("calendar.create_event", CREATE, KEY)
    assert result.output is not None and result.output["id"] == EVENT_ID
    assert [s.method for s in box.broker.seen] == ["POST", "GET"]


async def test_reconcile_done_and_not_done(box: Box) -> None:
    done = await box.runner.reconcile(
        ToolCall(
            tool_id="calendar.create_event", schema_version=1, input=CREATE, idempotency_key=KEY
        )
    )
    assert done.outcome == "done" and done.result is not None
    assert done.result.output is not None and done.result.output["id"] == EVENT_ID
    other = "run_cccc.call_4"
    box.broker.route(
        CALENDAR, [Answer("GET", f"{_EVENTS}/{calendar.event_id(other)}", status=404, body={})]
    )
    missing = await box.runner.reconcile(
        ToolCall(
            tool_id="calendar.create_event", schema_version=1, input=CREATE, idempotency_key=other
        )
    )
    assert missing.outcome == "not_done"


async def test_a_broker_refusal_is_never_not_done(box: Box) -> None:
    """A 404 from the broker (route refused) is not Google saying "no such event"."""
    box.broker.routes[CALENDAR] = [
        Answer(
            "GET",
            f"{_EVENTS}/{EVENT_ID}",
            status=404,
            body={"error": {"code": "broker.destination_not_bound", "message": "refused"}},
        )
    ]
    refused = await box.call("calendar.get_event", CREATE, KEY)
    assert refused.output == {"outcome": "unknown"}
