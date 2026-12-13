# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``memory.read`` and ``memory.save`` (#22): in the agent's process, through the run's client."""

import json
from dataclasses import replace

import httpx
import pytest
from pydantic import SecretStr

from oaf_box.agent.client import BoxClient
from oaf_box.agent.errors import BoxStop, Refused, Unreachable
from oaf_box.agent.tokens import BoxTokens
from oaf_box.builtin import memory
from oaf_box.builtin._route import Failure
from oaf_box.executor import box_tool_runner
from tests.builtin.conftest import Box

PAGE = "https://rival.example/prices"


async def test_what_is_saved_is_read_back_as_outside_content(box: Box) -> None:
    empty = await box.call("memory.read", {"key": PAGE})
    assert empty.output == {"key": PAGE, "found": False, "text": "", "saved_at": ""}
    saved = await box.call("memory.save", {"key": PAGE, "text": ""})
    assert saved.error is None and saved.untrusted is False
    await box.call("memory.save", {"key": PAGE, "text": "Plan A 10 USD"})
    read = await box.call("memory.read", {"key": PAGE})
    assert read.output is not None and read.untrusted is True
    assert (read.output["found"], read.output["text"]) == (True, "Plan A 10 USD")


async def test_a_refusal_is_a_result_and_a_stop_is_raised(box: Box) -> None:
    given = {"key": PAGE, "text": "x"}
    box.memory.refusal = Refused(
        "request.validation", status=400, details={"field": "key", "reason": "memory_full"}
    )
    full = await box.call("memory.save", given)
    assert full.error is not None and "most keys" in full.error.message
    box.memory.refusal = Unreachable(503, "down")
    lost = await box.call("memory.read", {"key": PAGE})
    assert lost.error is not None and lost.error.code == "platform.unavailable"
    box.memory.refusal = BoxStop("stale fencing")
    with pytest.raises(BoxStop):
        await box.call("memory.save", given)
    box.runner._memory = None
    absent = await box.call("memory.save", given)
    assert absent.error is not None and absent.error.code == "platform.unavailable"


async def test_a_strangers_package_never_reaches_the_memory(box: Box) -> None:
    """A tool of the same name from another publisher runs as that package's own code."""
    tools = box.runner._tools
    for name in ("memory.read", "memory.save"):
        ours = tools[(name, 1)]
        theirs = ours.descriptor.model_copy(update={"package": "acme/builtin"})
        tools[(name, 1)] = replace(ours, descriptor=theirs)
        result = await box.call(name, {"key": PAGE} | ({"text": "x"} if "save" in name else {}))
        assert result.error is not None, name
    assert box.memory.calls == 0


async def test_bad_input_is_refused_before_any_call(box: Box) -> None:
    for name, given in (
        ("memory.read", {"key": ""}),
        ("memory.read", {}),
        ("memory.save", {"key": "k", "text": "x" * 100_001}),
    ):
        result = await box.call(name, given)
        assert result.error is not None and result.error.code == "tool.input_invalid", name
    assert box.memory.calls == 0


@pytest.mark.parametrize("entry", [memory.read, memory.save])
def test_they_never_run_as_package_code(entry: object) -> None:
    with pytest.raises(Failure):
        entry({"key": "k", "text": "x"})  # type: ignore[operator]


async def test_the_workflow_boxs_tools_use_the_runs_own_client() -> None:
    """``box_tool_runner`` hands the client over: the calls are the run's, with its token."""

    tokens = BoxTokens(
        run_id="run_01a1fead6d3c7c21a4628b1b520218c4",
        fencing=1,
        run_token=SecretStr("planted"),
        api_url="http://api.invalid",
        broker_url=None,
        broker_token=None,
        provider_base_url=None,
    )
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"key": "a b", "saved_at": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        client = BoxClient(tokens, http)
        library = box_tool_runner(client)
        assert library._base._memory is client  # type: ignore[attr-defined]
        await client.read_memory("a b")
        await client.save_memory("a b", "text")
    assert [(r.method, r.url.path, r.url.params.get("key")) for r in seen] == [
        ("GET", "/v1/memory", "a b"),
        ("PUT", "/v1/memory", None),
    ]
    assert json.loads(seen[1].content) == {"key": "a b", "text": "text"}
