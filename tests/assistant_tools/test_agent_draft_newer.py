# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A workflow step runs its agent's published version, not the agent's newer draft.

Building an RSS workflow (8 Dec 2026), the assistant published a classifier (version 1,
one item out), then changed its draft to return ``{"items": [...]}`` and never published it again.
The workflow test ran version 1, the join step got no ``items``, the result was empty, and the
test succeeded. Nothing said the workflow ran an older agent than the one just edited.

So ``workflows.get``, ``workflows.request_test_run`` and ``workflows.request_publish`` name each
agent step whose agent has unpublished changes, in the answer's note and on the card. They warn and
never refuse.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_tools import SCHEMA, Box

#: Written out, not imported: the words the model and the person read are the expectation.
WARNING = (
    'Warning: step classify runs version 1 of the agent "News topic classifier", which has '
    "unpublished changes this workflow will not use until the agent is published "
    "(agents.request_publish)."
)


def _workflow(box: Box, agent_id: str) -> str:
    return box.api.add_workflow(
        graph={
            "nodes": [
                {"id": "start", "kind": {"slug": "trigger.manual", "version": 1}, "settings": {}},
                {
                    "id": "classify",
                    "kind": {"slug": "agent.published", "version": 1},
                    "settings": {"agent_id": agent_id},
                },
            ],
            "edges": [
                {
                    "from_node": "start",
                    "from_port": "main",
                    "to_node": "classify",
                    "to_port": "main",
                }
            ],
        }
    )


def _agent(box: Box, *, changed: bool) -> str:
    return box.api.add_agent(
        "News topic classifier",
        state="published",
        current_version=1,
        unpublished_changes=changed,
    )


def _card(box: Box, action_id: str) -> str:
    return str(box.api.actions[action_id]["description"])


def test_workflows_get_is_at_schema_version_2() -> None:
    assert SCHEMA["workflows.get"] == 2


async def test_get_names_an_agent_step_whose_agent_has_unpublished_changes() -> None:
    box = Box()
    wf = _workflow(box, _agent(box, changed=True))
    out = await box.run("workflows.get", workflow_id=wf)
    assert out.error is None, out.error
    assert out.output["note"] == WARNING
    assert out.output["workflow"]["id"] == wf


async def test_get_says_nothing_when_the_agent_is_published_as_it_is() -> None:
    box = Box()
    wf = _workflow(box, _agent(box, changed=False))
    out = await box.run("workflows.get", workflow_id=wf)
    assert out.error is None, out.error
    assert "note" not in out.output


async def test_get_still_answers_when_the_agent_cannot_be_read() -> None:
    box = Box()
    wf = _workflow(box, "agt_missing")
    out = await box.run("workflows.get", workflow_id=wf)
    assert out.error is None, out.error
    assert "note" not in out.output


@pytest.mark.parametrize(
    ("tool", "args"),
    [("workflows.request_test_run", {"input": {"title": "x"}}), ("workflows.request_publish", {})],
)
async def test_a_request_warns_the_assistant_and_the_card(tool: str, args: dict[str, Any]) -> None:
    box = Box()
    wf = _workflow(box, _agent(box, changed=True))
    out = await box.run(tool, workflow_id=wf, **args)
    assert out.error is None, out.error
    assert out.output["status"] == "waiting_for_approval"
    assert out.output["note"].startswith(WARNING)
    assert WARNING in _card(box, out.output["action_id"])


@pytest.mark.parametrize(
    ("tool", "args"),
    [("workflows.request_test_run", {"input": {"title": "x"}}), ("workflows.request_publish", {})],
)
async def test_a_request_with_the_agent_published_as_it_is_has_no_warning(
    tool: str, args: dict[str, Any]
) -> None:
    box = Box()
    wf = _workflow(box, _agent(box, changed=False))
    out = await box.run(tool, workflow_id=wf, **args)
    assert out.error is None, out.error
    assert "Warning:" not in out.output.get("note", "")
    assert "Warning:" not in _card(box, out.output["action_id"])
