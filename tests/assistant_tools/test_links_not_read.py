# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A workflow run whose agent step was given only a web address, and whose agent called no tool,
says so in what ``runs.get`` answers.

Seen on a fresh install (8 Dec 2026): the workflow passed the two feed addresses to a classifier
agent with no rss.read. It "classified" the addresses themselves, the test succeeded with two
made-up rows, and the assistant published it.
"""

from typing import Any

import pytest

from oaf_box.assistant_tools import runs
from tests.assistant_tools.test_tools import Box

RUN = "run_01a254ef51267c5b8d6f30a50517bc88"
CHILD = "run_01a254ef69b476c58e8fb11c17ef4e4f"
FEED = "https://feeds.bbci.co.uk/news/world/rss.xml"


def _event(seq: int, type_: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"id": f"evt_{seq}", "type": type_, "epoch": 1, "seq": seq, "payload": payload}


def _workflow_run(task: Any) -> list[dict[str, Any]]:
    return [
        _event(1, "run.step.started", {"node_id": "sources", "input": [{"slot": "x"}]}),
        _event(2, "run.child.started", {"run_id": RUN, "child_run_id": CHILD}),
        _event(3, "run.step.started", {"node_id": "classify", "input": [{"task": task}]}),
        _event(4, "run.step.succeeded", {"node_id": "classify", "output": []}),
        _event(5, "run.run.succeeded", {}),
    ]


def _agent_run(*, tool_call: bool) -> list[dict[str, Any]]:
    events = [_event(1, "run.engine.started", {})]
    if tool_call:
        events.append(_event(2, "run.tool_call.started", {"tool_id": "rss.read", "input": {}}))
    events.append(_event(3, "run.output.produced", {"data": {"category": "other"}}))
    return events


@pytest.fixture
def box() -> Box:
    box = Box()
    box.api.run_statuses[RUN] = ["succeeded"]
    box.api.run_fields[RUN] = {"output": {"items": [{"category": "other"}]}, "data_kept": True}
    return box


@pytest.mark.parametrize("wait", [{}, {"wait_s": 60}])
async def test_an_address_given_to_an_agent_that_read_nothing_is_named(
    box: Box, wait: dict[str, Any]
) -> None:
    box.api.events[RUN] = _workflow_run(FEED)
    box.api.events[CHILD] = _agent_run(tool_call=False)
    answer = await box.run("runs.get", run_id=RUN, **wait)
    assert answer.error is None, answer.error
    assert answer.output["links_not_read"] == ["classify"]
    assert answer.output["note"] == runs.LINKS_NOT_READ.format(steps="classify")
    assert "rss.read" in answer.output["note"]


async def test_an_agent_that_called_a_tool_is_not_named(box: Box) -> None:
    box.api.events[RUN] = _workflow_run(FEED)
    box.api.events[CHILD] = _agent_run(tool_call=True)
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.error is None, answer.error
    assert "links_not_read" not in answer.output and "note" not in answer.output


@pytest.mark.parametrize(
    "task", ["Title: Storm hits coast", f"Read {FEED} and classify", {"url": FEED}]
)
async def test_a_task_that_is_not_only_an_address_is_not_named(box: Box, task: Any) -> None:
    box.api.events[RUN] = _workflow_run(task)
    box.api.events[CHILD] = _agent_run(tool_call=False)
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.error is None, answer.error
    assert "links_not_read" not in answer.output


async def test_a_child_whose_events_cannot_be_read_is_not_named(box: Box) -> None:
    box.api.events[RUN] = _workflow_run(FEED)
    box.api.events[CHILD] = [_event(n, "run.progress.reported", {}) for n in range(1, 201)]
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.error is None, answer.error
    assert "links_not_read" not in answer.output


def _failed_on(message: str) -> list[dict[str, Any]]:
    return [
        _event(1, "run.step.started", {"node_id": "classify", "step_id": "stp_1", "input": []}),
        _event(
            2,
            "run.step.failed",
            {"step_id": "stp_1", "error": {"code": "expression.field_missing", "message": message}},
        ),
        _event(3, "run.run.failed", {}),
    ]


async def test_a_field_looked_for_in_items_that_hold_only_an_address_is_explained() -> None:
    box = Box()
    box.api.run_statuses[RUN] = ["failed"]
    box.api.events[RUN] = _failed_on('field "title" not found in item 0; item has: url')
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.error is None, answer.error
    detail = 'Step classify looked for "title" but its items have only url'
    assert answer.output["note"] == runs.ADDRESS_NOT_CONTENT.format(detail=detail)
    assert '{"task": "item.url"}' in answer.output["note"]


@pytest.mark.parametrize(
    "message",
    [
        'field "title" not found in item 0; item has: url, title_text',
        'field "url" not found in item 0; item has: link',
        "something else entirely",
    ],
)
async def test_other_missing_fields_are_not_explained_that_way(message: str) -> None:
    box = Box()
    box.api.run_statuses[RUN] = ["failed"]
    box.api.events[RUN] = _failed_on(message)
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.error is None, answer.error
    assert "note" not in answer.output
