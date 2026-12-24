# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A workflow step runs its agent's published version, not the agent's newer draft.

Building an RSS workflow (8 Dec 2026), the assistant published a classifier (version 1,
one item out), then changed its draft to return ``{"items": [...]}`` and never published it again.
The workflow test ran version 1, the join step got no ``items``, the result was empty, and the
test succeeded. Nothing said the workflow ran an older agent than the one just edited.

So ``workflows.get`` and ``workflows.request_publish`` name each agent step whose agent has
unpublished changes, in the answer's note and on the card, and ``workflows.request_test_run``
refuses until the agent is published.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_tools import SCHEMA, Box

#: Written out, not imported: the words the model and the person read are the expectation.
WARNING = (
    'Warning: step classify runs version 1 of the agent "News topic classifier", which has '
    "unpublished changes this workflow will not use until the agent is published: call "
    "agents.request_publish with agent_id {agent}."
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
        tools=[{"tool_id": "rss.read", "schema_version": 1}],
    )


def _card(box: Box, action_id: str) -> str:
    return str(box.api.actions[action_id]["description"])


def test_workflows_get_is_at_schema_version_2() -> None:
    assert SCHEMA["workflows.get"] == 2


async def test_get_names_an_agent_step_whose_agent_has_unpublished_changes() -> None:
    box = Box("build_workflow")
    agent = _agent(box, changed=True)
    wf = _workflow(box, agent)
    out = await box.run("workflows.get", workflow_id=wf)
    assert out.error is None, out.error
    assert out.output["note"] == WARNING.format(agent=agent)
    assert out.output["workflow"]["id"] == wf


async def test_get_says_nothing_when_the_agent_is_published_as_it_is() -> None:
    box = Box("build_workflow")
    wf = _workflow(box, _agent(box, changed=False))
    out = await box.run("workflows.get", workflow_id=wf)
    assert out.error is None, out.error
    assert "note" not in out.output


async def test_get_still_answers_when_the_agent_cannot_be_read() -> None:
    box = Box("build_workflow")
    wf = _workflow(box, "agt_missing")
    out = await box.run("workflows.get", workflow_id=wf)
    assert out.error is None, out.error
    assert "note" not in out.output


async def test_a_test_asks_for_the_agent_publish_instead() -> None:
    """With only the warning, the assistant tested the old version again, or said it had asked to
    publish the agent and waited for an approval that did not exist (8 Dec 2026)."""
    box = Box("build_workflow")
    agent = _agent(box, changed=True)
    wf = _workflow(box, agent)
    out = await box.run("workflows.request_test_run", workflow_id=wf, input={"title": "x"})
    assert out.error is None, out.error
    action = out.output["action_id"]
    assert out.output == {
        "status": "waiting_for_approval",
        "action_id": action,
        "publishes_agent": agent,
        "note": (
            'No test was started. Step classify runs the agent "News topic classifier", whose '
            "draft is not published, so this asked a person to publish that agent instead: "
            f"action_id {action}, kind agent publish. It waits for their approval. Once approved, "
            f"call agents.request_publish with agent_id {agent} and action_id {action}, then ask "
            "for the test again."
        ),
    }
    card = box.api.actions[action]
    assert (card["subject"], card["confirms"]["operation_id"]) == (
        "Publish this agent: News topic classifier",
        "publishAgent",
    )


async def test_the_publish_it_asked_for_is_confirmed_by_agents_request_publish() -> None:
    box = Box("build_workflow")
    agent = _agent(box, changed=True)
    wf = _workflow(box, agent)
    out = await box.run("workflows.request_test_run", workflow_id=wf, input={"title": "x"})
    box.api.answer(out.output["action_id"], "approve")
    done = await box.run(
        "agents.request_publish", agent_id=agent, action_id=out.output["action_id"]
    )
    assert done.error is None, done.error
    assert done.output["status"] == "done"


def test_the_test_tool_is_at_schema_version_4() -> None:
    assert SCHEMA["workflows.request_test_run"] == 4


@pytest.mark.parametrize(("tool", "args"), [("workflows.request_publish", {})])
async def test_a_request_warns_the_assistant_and_the_card(tool: str, args: dict[str, Any]) -> None:
    box = Box("build_workflow")
    agent = _agent(box, changed=True)
    wf = _workflow(box, agent)
    out = await box.run(tool, workflow_id=wf, **args)
    assert out.error is None, out.error
    assert out.output["status"] == "waiting_for_approval"
    assert out.output["note"].startswith(WARNING.format(agent=agent))
    assert WARNING.format(agent=agent) in _card(box, out.output["action_id"])


@pytest.mark.parametrize(
    ("tool", "args"),
    [("workflows.request_test_run", {"input": {"title": "x"}}), ("workflows.request_publish", {})],
)
async def test_a_request_with_the_agent_published_as_it_is_has_no_warning(
    tool: str, args: dict[str, Any]
) -> None:
    box = Box("build_workflow")
    wf = _workflow(box, _agent(box, changed=False))
    out = await box.run(tool, workflow_id=wf, **args)
    assert out.error is None, out.error
    assert "Warning:" not in out.output.get("note", "")
    assert "Warning:" not in _card(box, out.output["action_id"])


async def test_the_publish_id_given_back_to_the_test_tool_says_what_it_is() -> None:
    """Seen on a build: the assistant passed the agent-publish id to the test tool, read "does not
    confirm this request" as a stuck approval and asked the person to clear it."""
    box = Box("build_workflow")
    agent = _agent(box, changed=True)
    wf = _workflow(box, agent)
    out = await box.run("workflows.request_test_run", workflow_id=wf, input={"title": "x"})
    action = out.output["action_id"]
    waiting = await box.run("workflows.request_test_run", workflow_id=wf, action_id=action)
    assert waiting.error is None, waiting.error
    assert waiting.output["status"] == "waiting_for_approval"
    box.api.answer(action, "approve")
    await box.run("agents.request_publish", agent_id=agent, action_id=action)
    done = await box.run("workflows.request_test_run", workflow_id=wf, action_id=action)
    assert done.error is None, done.error
    assert done.output["status"] == "already_used"
    assert done.output["note"] == (
        f"action_id {action} was the agent's publish, and it is done. Ask for the test now with "
        "workflows.request_test_run without action_id."
    )
