# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A run's failed tool calls are in what ``runs.get`` answers, and a test run says what it sends.

Seen on a fresh install: an agent's test run fetched a host the agent may not reach, got
``tool.host_not_allowed``, wrote an empty CSV and ended ``succeeded``. ``runs.get`` answered only
the run, so the assistant told the person the page was fetched and nothing was found. The test
run had been asked for with no ``input``, so the agent got no URL and its model chose one.
"""

from typing import Any

import pytest

from oaf_box.assistant_tools import runs
from tests.assistant_tools.test_tools import Box

RUN = "run_01a23a088d857a8082bdb393b7586819"
REFUSED = {
    "code": "tool.host_not_allowed",
    "message": "apnews.com is not one of this agent's allowed hosts",
}


def _event(seq: int, type_: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"id": f"evt_{seq}", "type": type_, "epoch": 1, "seq": seq, "payload": payload}


def _refused_run() -> list[dict[str, Any]]:
    return [
        _event(1, "run.run.started", {}),
        _event(
            2,
            "run.tool_call.started",
            {"tool_id": "web.fetch", "input": {"url": "https://apnews.com/hub/economy"}},
        ),
        _event(3, "run.tool_call.completed", {"tool_id": "web.fetch", "error": REFUSED}),
        _event(4, "run.tool_call.completed", {"tool_id": "web.fetch", "error": None, "output": {}}),
        _event(5, "run.output.produced", {"data": {"csv_content": "title,link\n,,\n"}}),
        _event(6, "run.run.succeeded", {}),
    ]


@pytest.fixture
def box() -> Box:
    return Box()


@pytest.mark.parametrize("wait", [{}, {"wait_s": 60}])
async def test_a_succeeded_run_with_a_refused_tool_call_says_so(
    box: Box, wait: dict[str, Any]
) -> None:
    box.api.run_statuses[RUN] = ["succeeded"]
    box.api.events[RUN] = _refused_run()
    answer = await box.run("runs.get", run_id=RUN, **wait)
    assert answer.error is None, answer.error
    assert answer.output["run"] == {"id": RUN, "status": "succeeded"}
    assert answer.output["failed_tool_calls"] == [{"tool_id": "web.fetch", **REFUSED}]
    assert answer.output["note"] == runs.FAILED_CALLS.format(count=1)


async def test_a_run_whose_tool_calls_all_worked_answers_as_before(box: Box) -> None:
    box.api.run_statuses[RUN] = ["succeeded"]
    box.api.events[RUN] = [e for e in _refused_run() if e["payload"].get("error") is None]
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.output == {"run": {"id": RUN, "status": "succeeded"}}


async def test_a_run_that_has_not_ended_is_not_read_for_events(box: Box) -> None:
    box.api.run_statuses[RUN] = ["running"]
    box.api.events[RUN] = _refused_run()
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.output == {"run": {"id": RUN, "status": "running"}}
    assert "listRunEvents" not in box.api.operations()


async def test_failed_calls_on_a_later_page_are_found(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs, "EVENT_PAGE_ROWS", 2)
    box.api.run_statuses[RUN] = ["succeeded"]
    box.api.events[RUN] = _refused_run()
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.output["failed_tool_calls"] == [{"tool_id": "web.fetch", **REFUSED}]
    assert "events_not_all_read" not in answer.output


async def test_a_run_with_more_events_than_read_says_so(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs, "EVENT_PAGE_ROWS", 1)
    monkeypatch.setattr(runs, "EVENT_PAGES", 2)
    box.api.run_statuses[RUN] = ["succeeded"]
    box.api.events[RUN] = _refused_run()
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.output["events_not_all_read"] is True
    assert "failed_tool_calls" not in answer.output


async def test_a_test_run_asked_for_with_no_input_is_refused(box: Box) -> None:
    agent = box.api.add_agent()
    refused = await box.run(
        "agents.request_test_run", agent_id=agent, reason="Test on https://news.ycombinator.com"
    )
    assert refused.error is not None and refused.error.code == "tool.input_invalid"
    assert '{"message":' in str(refused.error.message)
    assert box.api.actions == {}
    # An agent that needs no input is still tested, with an empty input said out loud.
    asked = await box.run("agents.request_test_run", agent_id=agent, input={})
    assert asked.error is None and asked.output["status"] == "waiting_for_approval"
