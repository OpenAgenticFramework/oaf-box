# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A run that succeeded with an empty output says so in what ``runs.get`` answers.

Seen on a fresh install: a workflow's join produced no items, its save step was skipped, and the
run ended ``succeeded`` with ``{"items": []}``. Nothing in ``runs.get`` said the output was empty.
"""

from typing import Any

import pytest

from oaf_box.assistant_tools import runs
from tests.assistant_tools.test_tools import Box

RUN = "run_01a25405c5b371ed97b696a4fd09a68b"
FILE = {"name": "out.json", "$file": "fil_1", "content_type": "application/json"}
EMPTY = [
    None,
    "",
    "  ",
    [],
    {},
    {"items": []},
    {"data": None, "file_ids": [], "answer": None},
    {"json": "[]"},
    {"json": " {} "},
    {"json": "null"},
    {"file": {**FILE, "size": 2}},
    {"file": {**FILE, "size": 0}},
    # Seen on a fresh install: a join dropped every item and saved "[]".
    {"items": [{"file": {**FILE, "size": 2}, "json": "[]"}]},
]
NOT_EMPTY = [
    {"items": [{"title": "x"}]},
    {"data": {"category": "politics"}, "file_ids": []},
    {"answer": "Done.", "data": None},
    {"file_ids": ["fil_1"]},
    {"count": 0},
    {"ok": False},
    {"json": '[{"a":1}]'},
    {"json": "0"},
    {"json": "not json"},
    {"file": {**FILE, "size": 3}},
    {"items": [{"file": {**FILE, "size": 3}, "json": "[]"}]},
]


@pytest.fixture
def box() -> Box:
    return Box()


@pytest.mark.parametrize("value", EMPTY)
def test_what_counts_as_empty(value: Any) -> None:
    assert runs.is_empty(value)


@pytest.mark.parametrize("value", NOT_EMPTY)
def test_what_counts_as_output(value: Any) -> None:
    assert not runs.is_empty(value)


@pytest.mark.parametrize("wait", [{}, {"wait_s": 60}])
async def test_a_succeeded_run_with_no_items_says_so(box: Box, wait: dict[str, Any]) -> None:
    box.api.run_statuses[RUN] = ["succeeded"]
    box.api.run_fields[RUN] = {"output": {"items": []}, "data_kept": True}
    answer = await box.run("runs.get", run_id=RUN, **wait)
    assert answer.error is None, answer.error
    assert answer.output["empty_output"] is True
    assert answer.output["note"] == runs.EMPTY_OUTPUT


async def test_a_run_with_output_answers_as_before(box: Box) -> None:
    box.api.run_statuses[RUN] = ["succeeded"]
    box.api.run_fields[RUN] = {"output": {"items": [{"title": "x"}]}, "data_kept": True}
    answer = await box.run("runs.get", run_id=RUN)
    assert "empty_output" not in answer.output and "note" not in answer.output


@pytest.mark.parametrize(
    ("status", "fields"),
    [
        ("failed", {"output": None, "data_kept": True}),
        ("running", {"output": None, "data_kept": True}),
        ("succeeded", {"output": None, "data_kept": False}),
        ("succeeded", {"output": None, "summary_only": True}),
        ("succeeded", {}),
    ],
)
async def test_an_output_not_kept_or_not_final_is_not_judged(
    box: Box, status: str, fields: dict[str, Any]
) -> None:
    box.api.run_statuses[RUN] = [status]
    box.api.run_fields[RUN] = fields
    answer = await box.run("runs.get", run_id=RUN)
    assert "empty_output" not in answer.output


async def test_both_notes_are_kept(box: Box) -> None:
    box.api.run_statuses[RUN] = ["succeeded"]
    box.api.run_fields[RUN] = {"output": {}, "data_kept": True}
    error = {"code": "tool.host_not_allowed", "message": "no"}
    box.api.events[RUN] = [
        {
            "id": "evt_1",
            "type": "run.tool_call.completed",
            "epoch": 1,
            "seq": 1,
            "payload": {"tool_id": "web.fetch", "error": error},
        }
    ]
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.output["empty_output"] is True
    assert answer.output["note"] == f"{runs.FAILED_CALLS.format(count=1)} {runs.EMPTY_OUTPUT}"


async def test_a_saved_empty_list_says_so(box: Box) -> None:
    box.api.run_statuses[RUN] = ["succeeded"]
    output = {"items": [{"file": {**FILE, "size": 2}, "json": "[]"}]}
    box.api.run_fields[RUN] = {"output": output, "data_kept": True}
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.output["empty_output"] is True
