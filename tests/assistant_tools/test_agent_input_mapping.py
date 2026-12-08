# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""An ``input`` mapping into a step whose agent declares no input fields is refused, and says to
map ``task`` instead.

Building an RSS workflow (8 Dec 2026), the assistant copied the tool description's ``input``
example into the edge of an agent with no input schema. The step never got its message and the
test failed on fields the items did not have.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_agent_draft_newer import _workflow
from tests.assistant_tools.test_tools import Box

INPUT = {"input": '{"title": item.title, "summary": item.summary}'}
REFUSAL = (
    'the agent "Feed reader" declares no input fields (input_schema), so its step reads only task: '
    'map the message into task from a field the step before outputs, e.g. {"task": "item.url"}'
)
EDGE = {"from_node": "start", "to_node": "classify"}


def _box(input_schema: Any) -> tuple[Box, str]:
    box = Box()
    agent = box.api.add_agent(
        "Feed reader", state="published", current_version=1, input_schema=input_schema
    )
    return box, _workflow(box, agent)


@pytest.mark.parametrize("schema", [None, {"type": "object", "properties": {}}])
async def test_set_mapping_refuses_input_into_an_agent_with_no_input_fields(schema: Any) -> None:
    box, wf = _box(schema)
    out = await box.run("workflows.set_mapping", workflow_id=wf, edge=EDGE, value=INPUT)
    assert out.error is not None
    assert (out.error.code, out.error.message) == ("tool.input_invalid", REFUSAL)
    assert not [r for r in box.api.requests if r.operation == "updateWorkflowDraft"]


async def test_set_mapping_takes_input_for_an_agent_with_input_fields() -> None:
    box, wf = _box({"type": "object", "properties": {"title": {"type": "string"}}})
    out = await box.run("workflows.set_mapping", workflow_id=wf, edge=EDGE, value=INPUT)
    assert out.error is None, out.error


async def test_set_mapping_takes_task_for_any_agent() -> None:
    box, wf = _box(None)
    out = await box.run(
        "workflows.set_mapping", workflow_id=wf, edge=EDGE, value={"task": "item.url"}
    )
    assert out.error is None, out.error


async def test_connect_nodes_refuses_input_into_an_agent_with_no_input_fields() -> None:
    box, wf = _box(None)
    box.api.workflows[wf]["graph"]["edges"] = []
    out = await box.run(
        "workflows.connect_nodes",
        workflow_id=wf,
        from_node="start",
        to_node="classify",
        mapping=INPUT,
    )
    assert out.error is not None
    assert (out.error.code, out.error.message) == ("tool.input_invalid", REFUSAL)


SOURCES = "def run(items):\n    return [{'url': 'https://a.example/feed.xml'}, {'url': 'https://b.example/rss'}]"


def _sources_box() -> tuple[Box, str]:
    box = Box()
    agent = box.api.add_agent("Feed reader", state="published", current_version=1)
    wf = _workflow(box, agent)
    box.api.workflows[wf]["graph"]["nodes"][0] = {
        "id": "start",
        "kind": {"slug": "data.code", "version": 1},
        "settings": {"source": SOURCES},
    }
    return box, wf


async def test_a_field_the_step_before_never_outputs_is_refused() -> None:
    box, wf = _sources_box()
    out = await box.run(
        "workflows.set_mapping", workflow_id=wf, edge=EDGE, value={"task": "Title: {{item.title}}"}
    )
    assert out.error is not None
    assert out.error.code == "tool.input_invalid"
    assert out.error.message == (
        "step start outputs items with only url, so item.title does not exist there. A web "
        'address is not its content: map {"task": "item.url"} and let the agent read it with '
        "rss.read or web.fetch"
    )


async def test_a_field_the_step_before_outputs_is_taken() -> None:
    box, wf = _sources_box()
    out = await box.run(
        "workflows.set_mapping", workflow_id=wf, edge=EDGE, value={"task": "item.url"}
    )
    assert out.error is None, out.error


async def test_a_step_whose_output_cannot_be_read_without_running_it_is_not_judged() -> None:
    box, wf = _sources_box()
    box.api.workflows[wf]["graph"]["nodes"][0]["settings"]["source"] = (
        "def run(items):\n    return [dict(i, n=1) for i in items]"
    )
    out = await box.run(
        "workflows.set_mapping", workflow_id=wf, edge=EDGE, value={"task": "item.title"}
    )
    assert out.error is None, out.error
