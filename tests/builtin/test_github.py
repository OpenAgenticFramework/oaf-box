# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""GitHub issues: read, act with a marker, and reconcile by the marker, failing closed."""

import json

from oaf_kernel.contracts.m05_tools import ToolCall

from oaf_box.builtin import github
from tests.builtin.broker import Answer
from tests.builtin.conftest import Box
from tests.builtin.upstream import GITHUB, KEY, issue

ISSUE = {"repository": "acme/widgets", "title": "Nightly build failed", "body": "It failed."}
COMMENT = {"repository": "acme/widgets", "number": 42, "body": "Looking."}
_ISSUES = "/repos/acme/widgets/issues"
_SCAN = {"state": "all", "sort": "created", "direction": "desc", "per_page": "100"}


async def test_get_and_list_issues(box: Box) -> None:
    got = await box.call("github.get_issue", {"repository": "acme/widgets", "number": 42})
    assert got.output is not None and got.output["labels"] == ["bug"]
    listed = await box.call("github.list_issues", {"repository": "acme/widgets", "per_page": 30})
    assert listed.output is not None
    assert [i["is_pull_request"] for i in listed.output["issues"]] == [False, True]


async def test_create_and_comment_end_with_the_keys_marker(box: Box) -> None:
    await box.call("github.create_issue", ISSUE, KEY)
    body = json.loads(box.broker.seen[-1].body)["body"]
    assert body.endswith(github.marker(KEY)) and KEY not in body
    await box.call("github.comment", COMMENT, KEY)
    assert json.loads(box.broker.seen[-1].body)["body"].endswith(github.marker(KEY))


async def test_a_body_holding_the_marker_opening_is_refused(box: Box) -> None:
    forged = dict(ISSUE, body=f"x {github.MARKER_OPENING}abc -->")
    result = await box.call("github.create_issue", forged, KEY)
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert not box.broker.seen


async def test_reconcile_create_issue_done(box: Box) -> None:
    outcome = await box.runner.reconcile(
        ToolCall(tool_id="github.create_issue", schema_version=1, input=ISSUE, idempotency_key=KEY)
    )
    assert outcome.outcome == "done" and outcome.result is not None
    assert outcome.result.output == {
        "number": 43,
        "html_url": "https://github.com/acme/widgets/issues/43",
    }


async def test_a_missing_marker_is_unknown_even_when_every_page_was_read(box: Box) -> None:
    """The marker can be edited out of a body, so its absence is no proof the comment was not
    made: unknown, never not_done."""
    box.broker.route(
        GITHUB,
        [
            Answer(
                "GET",
                f"{_ISSUES}/42/comments",
                query={"per_page": "100", "page": "1"},
                body=[{"id": 1, "body": "unrelated", "html_url": "u"}],
            )
        ],
    )
    outcome = await box.runner.reconcile(
        ToolCall(tool_id="github.comment", schema_version=1, input=COMMENT, idempotency_key=KEY)
    )
    assert outcome.outcome == "unknown"


async def test_reconcile_is_unknown_when_the_scan_could_not_finish(box: Box) -> None:
    other = "run_bbbb.call_5"
    full = [issue(n, "x", "no marker") for n in range(100)]
    box.broker.routes[GITHUB] = [
        Answer("GET", _ISSUES, query={**_SCAN, "page": str(p)}, body=full) for p in (1, 2, 3)
    ]
    outcome = await box.runner.reconcile(
        ToolCall(
            tool_id="github.create_issue", schema_version=1, input=ISSUE, idempotency_key=other
        )
    )
    assert outcome.outcome == "unknown"


async def test_two_marked_items_are_unknown(box: Box) -> None:
    marked = f"x\n\n{github.marker(KEY)}"
    box.broker.routes[GITHUB] = [
        Answer(
            "GET",
            _ISSUES,
            query={**_SCAN, "page": "1"},
            body=[issue(1, "a", marked), issue(2, "b", marked)],
        )
    ]
    found = await box.call("github.find_by_marker", ISSUE, KEY)
    assert found.output == {"outcome": "unknown"}


async def test_github_answers_map_to_github_codes_and_broker_refusals_to_theirs(box: Box) -> None:
    box.broker.route(
        GITHUB, [Answer("GET", f"{_ISSUES}/7", status=404, body={"message": "Not Found"})]
    )
    missing = await box.call("github.get_issue", {"repository": "acme/widgets", "number": 7})
    assert missing.error is not None and missing.error.code == "github.not_found"
    assert "Not Found" not in missing.error.message  # nothing GitHub wrote reaches the message
    refused = await box.call("github.get_issue", {"repository": "acme/widgets", "number": 8})
    assert refused.error is not None and refused.error.code == "broker.path_refused"
