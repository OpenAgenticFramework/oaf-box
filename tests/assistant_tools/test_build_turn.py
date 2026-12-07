# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Two ways a workflow build lost a turn on the beta tester (OpenAgenticFramework#733, 3 Dec 2026).

* ``runs.events`` gave no cursor, so the model guessed one: it sent ``evt_0`` and then an event's
  id as ``after``, was refused ``run.event_cursor_invalid`` twice, and told the person a run that
  had succeeded "hasn't finished yet". The tool now answers ``next_after``, the cursor to read the
  later events from, and its schema states the cursor's form, so a guessed one is refused before
  any request with a message that says what to send.
* ``workflows.request_test_run`` asked for a test of a workflow whose ``agent.published`` step
  named an agent that had no published version yet. The run failed ``agent_not_pinned``, on this
  install and on the one before it. The tool now refuses up front and names the agent to publish.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_tools import Box, _descriptors

RUN = "run_01a23947169e76caa39b21422ac62939"


def _event(seq: int, kind: str, epoch: int = 1) -> dict[str, Any]:
    return {"id": f"evt_{seq:032x}", "epoch": epoch, "seq": seq, "type": kind, "payload": {}}


def _descriptor(tool_id: str) -> Any:
    return next(d for d in _descriptors() if d.tool_id == tool_id)


@pytest.fixture
def box() -> Box:
    return Box()


# ---------------------------------------------------------------- runs.events


async def test_the_later_events_of_a_run_are_read_with_the_cursor_the_tool_returned(
    box: Box,
) -> None:
    """The tester's case: the run was waiting at seq 10, finished later, and the model, in a later
    call, asked only for what came after what it had read."""
    box.api.events[RUN] = [_event(n, "run.step.started") for n in range(1, 10)]
    box.api.events[RUN].append(_event(10, "run.run.waiting"))
    first = await box.run("runs.events", run_id=RUN)
    assert first.error is None
    assert first.output["next_after"] == "1.10"
    box.api.events[RUN] += [_event(11, "run.step.succeeded"), _event(12, "run.run.succeeded")]
    later = await box.run("runs.events", run_id=RUN, after=first.output["next_after"])
    assert later.error is None
    assert [e["type"] for e in later.output["items"]] == ["run.step.succeeded", "run.run.succeeded"]
    assert later.output["next_after"] == "1.12"
    sent = [r for r in box.api.requests if r.operation == "listRunEvents"]
    assert [r.query for r in sent] == [{}, {"after": "1.10"}]


async def test_no_new_events_keeps_the_cursor_it_was_given(box: Box) -> None:
    box.api.events[RUN] = [_event(1, "run.run.queued")]
    nothing = await box.run("runs.events", run_id=RUN, after="1.1")
    assert nothing.error is None
    assert nothing.output["items"] == []
    assert nothing.output["next_after"] == "1.1"


async def test_a_run_with_no_events_yet_gives_no_cursor(box: Box) -> None:
    empty = await box.run("runs.events", run_id=RUN)
    assert empty.error is None
    assert empty.output == {"items": [], "reset": False}


@pytest.mark.parametrize("guessed", ["evt_0", "evt_95176344e02141fcb636a28dd234aac4", "10"])
async def test_an_event_id_as_the_cursor_is_refused_before_any_request(
    box: Box, guessed: str
) -> None:
    refused = await box.run("runs.events", run_id=RUN, after=guessed)
    assert refused.error is not None
    assert refused.error.code == "tool.input_invalid"
    assert box.api.requests == []


def test_the_cursor_is_described_where_the_model_reads_it() -> None:
    descriptor = _descriptor("runs.events")
    after = descriptor.input_schema["properties"]["after"]
    assert after["pattern"] == "^[0-9]{1,19}\\.[0-9]{1,19}$"
    assert after["description"] == (
        "Read only the events after this position: the next_after of an earlier answer for this "
        "run, never an event id. Leave it out to read from the first event."
    )
    assert descriptor.output_schema["properties"]["next_after"] == {"type": "string"}


# ---------------------------------------------------------------- workflows.request_test_run


def _calls_agent(box: Box, agent_id: str) -> str:
    return box.api.add_workflow(
        graph={
            "nodes": [
                {
                    "id": "feed",
                    "kind": {"slug": "trigger.manual", "version": 1},
                    "mode": "all_items",
                    "settings": {},
                    "position": {"x": 0, "y": 0},
                },
                {
                    "id": "classify",
                    "kind": {"slug": "agent.published", "version": 1},
                    "mode": "per_item",
                    "settings": {"agent_id": agent_id},
                    "position": {"x": 250, "y": 0},
                },
            ],
            "edges": [
                {"from_node": "feed", "from_port": "main", "to_node": "classify", "to_port": "main"}
            ],
        }
    )


async def test_a_test_of_a_workflow_whose_agent_is_not_published_is_refused_up_front(
    box: Box,
) -> None:
    agent = box.api.add_agent("News topic classifier", current_version=None)
    wf = _calls_agent(box, agent)
    refused = await box.run("workflows.request_test_run", workflow_id=wf)
    assert refused.error is not None
    assert refused.error.code == "workflow.reference_not_published"
    assert refused.error.message == (
        f'step classify uses the agent "News topic classifier" ({agent}), which has no published '
        "version yet, so a test run would fail with agent_not_pinned. Ask to publish it first "
        "(agents.request_publish), and ask for this test once it is published."
    )
    assert "createPendingAction" not in box.api.operations()


async def test_a_test_of_a_workflow_whose_agent_is_published_is_asked_for(box: Box) -> None:
    agent = box.api.add_agent("News topic classifier", current_version=1, state="published")
    wf = _calls_agent(box, agent)
    asked = await box.run("workflows.request_test_run", workflow_id=wf)
    assert asked.error is None
    assert asked.output["status"] == "waiting_for_approval"
    assert box.api.operations() == ["getWorkflow", "getAgent", "createPendingAction"]


def test_the_test_run_tool_says_to_publish_the_agent_first() -> None:
    description = _descriptor("workflows.request_test_run").description
    assert (
        "A step that uses a published agent (agent.published) runs that agent's published "
        "version: publish the agent first (agents.request_publish), then ask for the test."
    ) in description
