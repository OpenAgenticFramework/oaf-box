# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The assistant can start the test run it asked for and read it by its id (7 Dec 2026).

Measured on two fresh installs: after a test run request answered ``approved``, the assistant
called again with the action id and no input, and the approved test was refused as "not the one
the person approved", twice; it also looked for the run with ``runs.get`` and an agent id, or a
workflow id the tool did not take, while no run existed. Now a call with the action id alone runs
the approved input, the answers say that no run exists until that call and give its ``run_id``,
and ``runs.get`` takes a workflow id and can wait for a draft's latest test run.
"""

from typing import Any

import pytest

from oaf_box.assistant_tools import _api, runs
from tests.assistant_tools.test_runs_wait import Clock
from tests.assistant_tools.test_tools import Box, _descriptors
from tests.assistant_tools.test_workflow_tools import _with_graph


@pytest.fixture
def box() -> Box:
    return Box()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    planted = Clock()
    monkeypatch.setattr(runs, "_clock", planted.clock)
    monkeypatch.setattr(runs, "_sleep", planted.sleep)
    return planted


def _start(box: Box, operation: str) -> dict[str, Any]:
    return next(r for r in box.api.requests if r.operation == operation).body


async def test_an_agent_test_confirmed_with_the_action_id_alone_runs_the_approved_input(
    box: Box,
) -> None:
    """The measured case: the second call carried only ``agent_id`` and ``action_id``."""
    agent = box.api.add_agent()
    asked = await box.run(
        "agents.request_test_run",
        agent_id=agent,
        input={"url": "https://a.example"},
        thread_key="t1",
    )
    action_id = asked.output["action_id"]
    box.api.answer(action_id, "approve")
    done = await box.run("agents.request_test_run", agent_id=agent, action_id=action_id)
    assert done.error is None, done.error
    assert _start(box, "startAgentTestRun") == {
        "input": {"url": "https://a.example"},
        "thread_key": "t1",
        "approved_action_id": action_id,
    }
    run_id = box.api.test_runs[0]
    assert done.output["status"] == "done"
    assert done.output["run_id"] == run_id
    assert f"with run_id {run_id} and wait_s 60" in done.output["note"]


async def test_a_workflow_test_confirmed_with_the_action_id_alone_runs_the_approved_input(
    box: Box,
) -> None:
    workflow = _with_graph(box)
    asked = await box.run("workflows.request_test_run", workflow_id=workflow, input={"a": 1})
    action_id = asked.output["action_id"]
    box.api.answer(action_id, "approve")
    done = await box.run("workflows.request_test_run", workflow_id=workflow, action_id=action_id)
    assert done.error is None, done.error
    assert _start(box, "startWorkflowTestRun") == {
        "input": {"a": 1},
        "approved_action_id": action_id,
    }
    run_id = box.api.workflow_test_runs[0][0]
    assert done.output["run_id"] == run_id
    assert f"with run_id {run_id} and wait_s 60" in done.output["note"]


async def test_a_workflow_test_of_the_triggers_sample_still_runs_the_sample(box: Box) -> None:
    workflow = _with_graph(box)
    asked = await box.run("workflows.request_test_run", workflow_id=workflow)
    box.api.answer(asked.output["action_id"], "approve")
    done = await box.run(
        "workflows.request_test_run", workflow_id=workflow, action_id=asked.output["action_id"]
    )
    assert done.error is None, done.error
    assert box.api.workflow_test_runs[0][1] == {"input_source": "trigger"}


async def test_another_input_or_an_input_shortened_on_the_card_is_still_refused(box: Box) -> None:
    agent = box.api.add_agent()
    asked = await box.run("agents.request_test_run", agent_id=agent, input={"q": 1})
    box.api.answer(asked.output["action_id"], "approve")
    other = await box.run(
        "agents.request_test_run",
        agent_id=agent,
        action_id=asked.output["action_id"],
        input={"q": 2},
    )
    assert other.error is not None and other.error.code == "tool.input_invalid"
    assert "leave input out" in str(other.error.message)

    long = {"text": "x" * 3000}  # shown shortened on the card, so it cannot be read back
    asked = await box.run("agents.request_test_run", agent_id=agent, input=long)
    box.api.answer(asked.output["action_id"], "approve")
    alone = await box.run(
        "agents.request_test_run", agent_id=agent, action_id=asked.output["action_id"]
    )
    assert alone.error is not None and alone.error.code == "tool.input_invalid"
    assert "startAgentTestRun" not in box.api.operations()


async def test_an_input_line_that_does_not_match_the_digest_is_never_run(box: Box) -> None:
    agent = box.api.add_agent()
    asked = await box.run("agents.request_test_run", agent_id=agent, input={"q": 1})
    action = box.api.actions[asked.output["action_id"]]
    action["description"] = action["description"].replace('"q": 1', '"q": 9')
    box.api.answer(asked.output["action_id"], "approve")
    alone = await box.run(
        "agents.request_test_run", agent_id=agent, action_id=asked.output["action_id"]
    )
    assert alone.error is not None and alone.error.code == "tool.input_invalid"
    assert "startAgentTestRun" not in box.api.operations()


@pytest.mark.parametrize("tool", ["agents.request_test_run", "workflows.request_test_run"])
@pytest.mark.parametrize("at_creation", [True, False])
async def test_a_request_says_no_run_exists_until_it_is_called_again(
    tool: str, at_creation: bool
) -> None:
    box = Box()
    box.api.approve_at_creation = at_creation
    target = (
        {"agent_id": box.api.add_agent()}
        if tool.startswith("agents.")
        else {"workflow_id": _with_graph(box)}
    )
    asked = await box.run(tool, **target, input={})
    assert asked.error is None, asked.error
    assert asked.output["status"] == ("approved" if at_creation else "waiting_for_approval")
    assert _api.TEST_NOT_STARTED in asked.output["note"]


async def test_runs_get_lists_a_workflows_runs(box: Box) -> None:
    workflow = _with_graph(box)
    listed = await box.run("runs.get", workflow_id=workflow)
    assert listed.error is None, listed.error
    assert [r["definition"]["id"] for r in listed.output["items"]] == [workflow]


@pytest.mark.parametrize("kind", ["agent", "workflow"])
async def test_a_wait_for_a_draft_with_no_test_says_how_to_start_one(
    box: Box, clock: Clock, kind: str
) -> None:
    target = box.api.add_agent() if kind == "agent" else box.api.add_workflow(tested=False)
    refused = await box.run("runs.get", **{f"{kind}_id": target}, wait_s=60)
    assert refused.error is not None and refused.error.code == "tool.input_invalid"
    assert str(refused.error.message) == (
        f"{kind} {target} has no test run yet. A test run starts only when you call "
        f"{kind}s.request_test_run again with its action_id once it is approved; that answer "
        "gives the run_id to read"
    )
    assert "getRun" not in box.api.operations()


async def test_a_wait_for_a_workflow_reads_its_latest_test_until_it_ends(
    box: Box, clock: Clock
) -> None:
    workflow = box.api.add_workflow(tested=False)
    box.api.add_run("workflow", workflow, status="failed")
    latest = box.api.add_run("workflow", workflow, status="running")
    box.api.run_statuses[latest] = ["running", "succeeded"]
    answer = await box.run("runs.get", workflow_id=workflow, wait_s=60)
    assert answer.error is None, answer.error
    assert answer.output == {
        "run": {"id": latest, "status": "succeeded"},
        "ended": True,
        "run_id": latest,
    }
    assert clock.sleeps == [3.0]


async def test_a_wait_naming_both_an_agent_and_a_workflow_is_refused(
    box: Box, clock: Clock
) -> None:
    refused = await box.run("runs.get", agent_id="agt_1", workflow_id="wf_1", wait_s=30)
    assert refused.error is not None and refused.error.code == "tool.input_invalid"
    assert box.api.requests == []


def test_the_request_tools_say_where_the_run_id_comes_from() -> None:
    found = {d.tool_id: d for d in _descriptors()}
    assert found["agents.request_test_run"].schema_version == 2
    assert found["workflows.request_test_run"].schema_version == 3
    for tool in ("agents.request_test_run", "workflows.request_test_run"):
        descriptor = found[tool]
        assert "No test run exists until you call again with the action id" in (
            descriptor.description
        )
        assert "with that run_id and wait_s 60" in descriptor.description
        assert "leave input out to run the approved input" in descriptor.description
        assert descriptor.output_schema["properties"]["run_id"] == {"type": "string"}
    assert "workflow_id" in found["runs.get"].input_schema["properties"]
