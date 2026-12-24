# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A request M9 approved at creation is told as approved, and by whom (OpenAgenticFramework#611).

With the workspace's *Act without asking* on, or a build's own rule, M9 stores the publish or test
run's ``assistant_change`` already approved (``answered_by_kind = "setting"``). The request tools
used to answer ``waiting_for_approval`` anyway, and the model told the person each one was
"pending your approval". They now answer ``approved``, ``approved_by: automatically``, with a note
that says nobody was asked; the call is still made only by calling again with the id.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_tools import Box
from tests.assistant_tools.test_workflow_tools import _with_graph

REQUESTS = [
    ("agents.request_publish", "publishAgent"),
    ("agents.request_test_run", "startAgentTestRun"),
    ("workflows.request_publish", "publishWorkflow"),
    ("workflows.request_test_run", "startWorkflowTestRun"),
    ("workflows.request_triggers", "startWorkflowTriggers"),
]


def _target(box: Box, tool: str, *, tested: bool = True) -> dict[str, Any]:
    if tool.startswith("agents."):
        return {"agent_id": box.api.add_agent(tested=tested)}
    workflow_id = _with_graph(box)
    if tool == "workflows.request_triggers":
        box.api.workflows[workflow_id].update(state="published", published_version=1)
    return {"workflow_id": workflow_id}


def _args(tool: str) -> dict[str, Any]:
    if tool == "workflows.request_triggers":
        return {"enabled": True}
    return {"input": {}} if tool.endswith("request_test_run") else {}


@pytest.mark.parametrize(("tool", "operation"), REQUESTS)
async def test_an_action_approved_at_creation_is_answered_approved_automatically(
    tool: str, operation: str
) -> None:
    box = Box()
    box.api.approve_at_creation = True
    target = _target(box, tool)
    asked = await box.run(tool, **target, **_args(tool))
    assert asked.error is None, asked.error
    out = asked.output
    assert out["status"] == "approved"
    assert out["approved_by"] == "automatically"
    assert "nobody was asked" in out["note"]
    assert "waits for their approval" in out["note"]  # the "do not say" sentence
    assert "again" in out["note"]
    # Asking made no call: the call is still the second step.
    assert operation not in box.api.operations()

    done = await box.run(tool, **target, **_args(tool), action_id=out["action_id"])
    assert done.error is None, done.error
    assert done.output["status"] == "done"
    assert done.output["approved_by"] == "automatically"
    assert box.api.operations().count(operation) == 1


@pytest.mark.parametrize(("tool", "operation"), REQUESTS)
async def test_a_persons_approval_still_waits_and_then_reads_as_theirs(
    tool: str, operation: str
) -> None:
    box = Box()
    target = _target(box, tool)
    asked = await box.run(tool, **target, **_args(tool))
    assert asked.output["status"] == "waiting_for_approval"
    assert "approved_by" not in asked.output
    box.api.answer(asked.output["action_id"], "approve")
    done = await box.run(tool, **target, **_args(tool), action_id=asked.output["action_id"])
    assert done.error is None, done.error
    assert done.output["status"] == "done"
    assert done.output["approved_by"] == "person"
    assert box.api.operations().count(operation) == 1
