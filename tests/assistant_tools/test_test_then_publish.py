# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A test run is read before anything is said about it or a publish is asked for
(OpenAgenticFramework#750).

On the owner's tester the assistant started a test run, asked to publish straight away, and wrote
"The test run passed: 60 books" on the publish card before it had read the run at all. The confirmed
test run answers ``done`` the moment the run is *started*, with its ``run_id``; nothing in that
answer said the run had not finished or that its result was still unread, so ``done`` read as
"passed". The answer now says so, at the step where the order is decided.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_approved_at_creation import _args, _target
from tests.assistant_tools.test_tools import Box

#: Written out, not imported: the words the model reads are the expectation. Since 7 Dec 2026 it
#: names the run, which the answer also carries as ``run_id``.
READ_IT_FIRST = (
    "The test run {run_id} has started and has not finished. Before you say anything about it or "
    "ask to publish, read its result with runs.get, with run_id {run_id} and wait_s 60. In a "
    "publish request, say only what that result showed."
)


async def _done(tool: str, *, automatically: bool) -> dict[str, Any]:
    box = Box()
    box.api.approve_at_creation = automatically
    target = _target(box, tool)
    asked = await box.run(tool, **target, **_args(tool))
    assert asked.error is None, asked.error
    if not automatically:
        box.api.answer(asked.output["action_id"], "approve")
    done = await box.run(tool, **target, **_args(tool), action_id=asked.output["action_id"])
    assert done.error is None, done.error
    assert done.output["status"] == "done"
    return done.output


@pytest.mark.parametrize("automatically", [False, True])
@pytest.mark.parametrize("tool", ["agents.request_test_run", "workflows.request_test_run"])
async def test_a_started_test_run_says_to_read_it_before_asking_to_publish(
    tool: str, automatically: bool
) -> None:
    out = await _done(tool, automatically=automatically)
    assert out["note"].endswith(" " + READ_IT_FIRST.format(run_id=out["run_id"])), out["note"]
    # Who approved it is still said first, unchanged.
    first = "Approved automatically" if automatically else "A person approved it."
    assert out["note"].startswith(first)


@pytest.mark.parametrize("tool", ["agents.request_publish", "workflows.request_publish"])
async def test_a_publish_says_nothing_about_reading_a_test(tool: str) -> None:
    out = await _done(tool, automatically=False)
    assert out["note"] == "A person approved it."
