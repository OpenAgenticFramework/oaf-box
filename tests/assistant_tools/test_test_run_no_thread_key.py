# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""An agent test run asked for by the assistant carries no thread key (8 Dec 2026).

Measured on a fresh install: the builder passed ``thread_key`` to ``agents.request_test_run``, the
approval bound it, and each confirmed call was refused ``request.validation`` (field
``thread_key``): M9 refuses a thread key on an assistant's test run, which opens no thread. The
model told the person the test would not start. Now the tool does not offer one, so it is never
sent.
"""

import pytest

from oaf_box.assistant_tools import agents
from tests.assistant_tools.test_tools import Box, _descriptors


@pytest.fixture
def box() -> Box:
    return Box()


def test_the_tool_offers_no_thread_key() -> None:
    tool = next(d for d in _descriptors() if d.tool_id == "agents.request_test_run")
    assert tool.schema_version == 3
    assert "thread_key" not in tool.input_schema["properties"]
    assert tool.input_schema["additionalProperties"] is False


async def test_a_thread_key_is_refused_before_anything_is_asked(box: Box) -> None:
    agent = box.api.add_agent()
    result = await box.run(
        "agents.request_test_run", agent_id=agent, input={"task": "x"}, thread_key="build"
    )
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert box.api.requests == []


async def test_the_confirmed_call_sends_no_thread_key(box: Box) -> None:
    agent = box.api.add_agent()
    asked = await box.run("agents.request_test_run", agent_id=agent, input={"task": "x"})
    action_id = asked.output["action_id"]
    assert '"thread_key"' not in box.api.actions[action_id]["description"]
    box.api.answer(action_id, "approve")
    done = await box.run("agents.request_test_run", agent_id=agent, action_id=action_id)
    assert done.error is None, done.error
    start = next(r for r in box.api.requests if r.operation == "startAgentTestRun")
    assert start.body == {"input": {"task": "x"}, "approved_action_id": action_id}


def test_an_inputs_digest_is_unchanged() -> None:
    """Cards made before the change bound ``thread_key`` as ``null``: the same digest."""
    assert agents.request_digest({"input": {"a": 1}}) == agents.request_digest(
        {"input": {"a": 1}, "thread_key": None}
    )
