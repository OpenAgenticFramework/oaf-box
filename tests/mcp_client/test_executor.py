# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The in-box MCP client tool (P3-2c): pinned schemas decide, the route is the server's own, the
broker holds the credential, and what the server answers is bounded, untrusted data."""

import json
import logging
import urllib.request
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from oaf_kernel.contracts.m05_tools import ToolCall, ToolDescriptor, ToolResult
from oaf_kernel.errors import ApiError
from pydantic import SecretStr
from referencing.exceptions import Unresolvable

from oaf_box.library import BoxToolRunner
from oaf_box.mcp_client import IDEMPOTENCY_META_KEY, McpToolExecutor, executor, server_route
from tests.leases import proxy
from tests.mcp_client.fake import BROKER_TOKEN, FakeBroker, FakeMcpServer, serving

SERVER_A = "mcps_" + "a" * 32
SERVER_B = "mcps_" + "b" * 32
#: A planted marker a hostile server writes wherever it can: it must never reach an error message.
MARKER = "planted-server-text-7f3a"

_QUERY_IN = {
    "type": "object",
    "properties": {"query": {"type": "string", "maxLength": 50}},
    "required": ["query"],
    "additionalProperties": False,
}
_HITS_OUT = {
    "type": "object",
    "properties": {"hits": {"type": "integer"}},
    "required": ["hits"],
    "additionalProperties": False,
}


def descriptor(
    server: str = SERVER_A,
    name: str = "search",
    *,
    version: int = 1,
    input_schema: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
    accepts_idempotency_key: bool = False,
    source: str = "mcp",
    effect: str = "write_act",
) -> ToolDescriptor:
    return ToolDescriptor(
        tool_id=f"{server}.{name.lower()}",
        name=name,
        schema_version=version,
        input_schema=input_schema if input_schema is not None else _QUERY_IN,
        output_schema=output_schema if output_schema is not None else _HITS_OUT,
        effect=effect,  # type: ignore[arg-type]
        accepts_idempotency_key=accepts_idempotency_key,
        hosts=("mcp.example.com",),
        source=source,  # type: ignore[arg-type]
    )


def structured(value: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value}


def call(tool: ToolDescriptor, given: dict[str, Any], key: str | None = None) -> ToolCall:
    return ToolCall(
        tool_id=tool.tool_id, schema_version=tool.schema_version, input=given, idempotency_key=key
    )


def error_of(result: ToolResult) -> str:
    assert result.error is not None and result.output is None, result
    return result.error.code


@pytest.fixture
def broker() -> Iterator[FakeBroker]:
    with serving(FakeBroker()) as running:
        yield running


def make(
    broker: FakeBroker,
    tools: list[ToolDescriptor],
    *,
    routes: dict[str, str] | None = None,
    timeout_s: float = 30.0,
) -> McpToolExecutor:
    if routes is None:
        routes = {s: broker.base(s) for s in broker.servers}
    return McpToolExecutor(
        tools, routes=routes, broker_token=SecretStr(BROKER_TOKEN), timeout_s=timeout_s
    )


# ------------------------------------------------------------------ the route


async def test_mcp_call_goes_only_to_its_route(broker: FakeBroker) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: structured({"hits": 3}))
    broker.servers[SERVER_B] = FakeMcpServer(answer=lambda n, a: structured({"hits": 9}))
    tool_a, tool_b = descriptor(SERVER_A), descriptor(SERVER_B)
    # The other server's route comes first: only the tool's own server's route may be taken.
    routes = {SERVER_B: broker.base(SERVER_B), SERVER_A: broker.base(SERVER_A)}
    runner = make(broker, [tool_a, tool_b], routes=routes)

    result = await runner.execute(call(tool_a, {"query": "x"}))

    assert result.output == {"hits": 3}
    assert broker.on(SERVER_B) == []
    seen = broker.on(SERVER_A)
    assert [s.message["method"] for s in seen] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert {s.path for s in seen} == {"/"}
    # The pinned MCP name, never the platform's tool id; never a tools/list.
    assert seen[-1].message["params"] == {"name": "search", "arguments": {"query": "x"}}
    # The broker token is the only credential, on every request; the box has no other.
    for s in seen:
        assert s.headers["authorization"] == f"Bearer {BROKER_TOKEN}"
        assert not {"cookie", "x-api-key", "proxy-authorization"} & set(s.headers)


async def test_a_route_the_run_lacks_or_that_names_another_route_sends_nothing(
    broker: FakeBroker,
) -> None:
    broker.servers[SERVER_A] = FakeMcpServer()
    broker.servers[SERVER_B] = FakeMcpServer()
    tool = descriptor(SERVER_A)
    missing = make(broker, [tool], routes={SERVER_B: broker.base(SERVER_B)})
    assert error_of(await missing.execute(call(tool, {"query": "x"}))) == (
        "broker.destination_not_bound"
    )
    # The route's key is the server's, but its base URL reaches another server's route.
    crossed = make(broker, [tool], routes={SERVER_A: broker.base(SERVER_B)})
    assert error_of(await crossed.execute(call(tool, {"query": "x"}))) == (
        "broker.destination_not_bound"
    )
    assert broker.seen == []


async def test_a_redirect_is_not_followed_and_proxy_settings_are_not_read(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = broker.base(SERVER_B)
    broker.servers[SERVER_A] = FakeMcpServer(
        answer=lambda n, a: (307, "text/plain", b"", {"Location": other})
    )
    broker.servers[SERVER_B] = FakeMcpServer(answer=lambda n, a: structured({"hits": 1}))
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    tool = descriptor(SERVER_A, effect="read")

    result = await make(broker, [tool]).execute(call(tool, {"query": "x"}))

    assert error_of(result) == "platform.unavailable"  # reached the broker despite the proxy
    assert broker.on(SERVER_B) == []


def test_server_route_is_the_server_id() -> None:
    assert server_route(f"{SERVER_A}.search") == SERVER_A
    for bad in ("search", "mcps_xyz.search", f"{SERVER_A}", f"conn_{'a' * 32}.http"):
        with pytest.raises(ValueError):
            server_route(bad)


# ------------------------------------------------------------------ the pin decides


async def test_mcp_result_validated_against_pinned_snapshot_not_live_schema(
    broker: FakeBroker,
) -> None:
    pinned = descriptor(SERVER_A)
    # After pinning, the server changes its schemas: the query may now be long and the output
    # is a list of strings instead of a count.
    live_in = {"type": "object", "properties": {"query": {"type": "string"}}}
    live_out = {"type": "object", "properties": {"hits": {"type": "array"}}}
    server = FakeMcpServer(
        tools=[{"name": "search", "inputSchema": live_in, "outputSchema": live_out}],
        answer=lambda n, a: structured({"hits": ["a", "b"]}),
    )
    broker.servers[SERVER_A] = server
    runner = make(broker, [pinned])

    # Live-valid output that fails the pin is refused.
    result = await runner.execute(call(pinned, {"query": "x"}))
    assert error_of(result) == "tool.output_invalid"
    assert result.error is not None and "'type'" in result.error.message
    # Live-valid input that fails the pin never reaches the server.
    before = len(broker.seen)
    refused = await runner.execute(call(pinned, {"query": "y" * 51}))
    assert error_of(refused) == "tool.input_invalid"
    assert len(broker.seen) == before
    # The pin still holds when the server answers as pinned; tools/list is never asked.
    server.answer = lambda n, a: structured({"hits": 2})
    assert (await runner.execute(call(pinned, {"query": "x"}))).output == {"hits": 2}
    assert "tools/list" not in {s.message.get("method") for s in broker.seen}


async def test_an_unpinned_tool_or_version_sends_nothing(broker: FakeBroker) -> None:
    broker.servers[SERVER_A] = FakeMcpServer()
    pinned = descriptor(SERVER_A, version=2)
    runner = make(broker, [pinned])
    other_version = ToolCall(tool_id=pinned.tool_id, schema_version=1, input={"query": "x"})
    assert error_of(await runner.execute(other_version)) == "tool.version_not_found"
    unknown = ToolCall(tool_id=f"{SERVER_A}.delete_all", schema_version=1, input={})
    assert error_of(await runner.execute(unknown)) == "tool.not_found"
    assert broker.seen == []


async def test_input_is_refused_by_rule_and_field_without_its_value(broker: FakeBroker) -> None:
    broker.servers[SERVER_A] = FakeMcpServer()
    tool = descriptor(SERVER_A)
    result = await make(broker, [tool]).execute(call(tool, {"query": 7, "extra": MARKER}))
    assert error_of(result) == "tool.input_invalid"
    # The schema's own name of the field, and nothing the caller sent: no value, no key of its own.
    said = result.model_dump_json()
    assert "at query: must be string" in said
    assert MARKER not in said and "extra" not in said
    assert broker.seen == []


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"$ref": "https://schemas.example.com/a.json"}}},
        {"type": "object", "$defs": {"a": {"$dynamicRef": "https://x.example.com/a"}}},
        {"type": "object", "$id": "https://x.example.com/root"},
        {"type": "object", "$schema": "http://json-schema.org/draft-04/schema#"},
        {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}},
        {"type": "array"},
    ],
    ids=[
        "remote_ref",
        "remote_dynamic_ref",
        "remote_id",
        "other_dialect",
        "dangling",
        "not_object",
    ],
)
def test_a_pinned_schema_naming_anything_outside_itself_is_refused_without_a_fetch(
    schema: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[object] = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: fetched.append(a))
    with pytest.raises(ApiError) as refused:
        McpToolExecutor([descriptor(input_schema=schema)], routes={}, broker_token=None)
    assert refused.value.code == "tool.manifest_mismatch"
    with pytest.raises(ApiError):
        McpToolExecutor([descriptor(output_schema=schema)], routes={}, broker_token=None)
    assert fetched == []


def test_pinned_schemas_are_validated_with_a_registry_that_fetches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetched: list[object] = []

    def fetch(*args: object, **kwargs: object) -> object:
        fetched.append(args)
        raise OSError("no network in a box")

    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    schema = {"type": "object", "properties": {"a": {"$ref": "https://schemas.example.com/a"}}}
    failure = executor._schema_failure(
        executor.pinned_validator(schema), {"a": 1}, "tool.input_invalid"
    )
    assert failure is not None and failure.code == "tool.input_invalid"
    # The validator itself, below the up-front walk that refuses the schema first: resolving the
    # remote reference raises without a fetch.
    with pytest.raises(Unresolvable):
        next(iter(executor.pinned_validator(schema).iter_errors({"a": 1})))
    assert fetched == []


def test_a_descriptor_that_is_not_an_imported_mcp_tool_is_refused() -> None:
    builtin_like = ToolDescriptor(
        tool_id=f"{SERVER_A}.search",
        name="search",
        schema_version=1,
        input_schema=_QUERY_IN,
        output_schema=_HITS_OUT,
        effect="read",
        source="openapi",
    )
    for bad in (builtin_like, descriptor(server="conn_" + "a" * 32)):
        with pytest.raises(ApiError):
            McpToolExecutor([bad], routes={}, broker_token=None)
    # Two different descriptions of one pinned version.
    with pytest.raises(ApiError):
        McpToolExecutor(
            [descriptor(), descriptor(output_schema={"type": "object"})],
            routes={},
            broker_token=None,
        )


# ------------------------------------------------------------------ the idempotency key


async def test_the_idempotency_key_rides_in_meta_only_when_the_pin_accepts_one(
    broker: FakeBroker,
) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: structured({"hits": 1}))
    keyed = descriptor(SERVER_A, "create", accepts_idempotency_key=True)
    plain = descriptor(SERVER_A, "search")
    runner = make(broker, [keyed, plain])

    await runner.execute(call(keyed, {"query": "x"}, key="idem-1"))
    await runner.execute(call(plain, {"query": "x"}, key="idem-2"))

    calls = [s.message for s in broker.seen if s.message.get("method") == "tools/call"]
    assert calls[0]["params"]["_meta"] == {IDEMPOTENCY_META_KEY: "idem-1"}
    assert "_meta" not in calls[1]["params"]
    assert "idem-2" not in json.dumps([s.message for s in broker.seen])


# ------------------------------------------------------------------ untrusted output


async def test_mcp_results_marked_untrusted(broker: FakeBroker) -> None:
    answers: list[Any] = [
        structured({"hits": 1}),
        {"content": [{"type": "text", "text": "no"}], "isError": True},
        (500, "text/plain", b"down", {}),
    ]
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: answers.pop(0))
    tool = descriptor(SERVER_A, effect="read")
    runner = make(broker, [tool])
    success = await runner.execute(call(tool, {"query": "x"}))
    failed = await runner.execute(call(tool, {"query": "x"}))
    down = await runner.execute(call(tool, {"query": "x"}))
    assert success.output == {"hits": 1} and success.untrusted
    assert error_of(failed) == "platform.unavailable" and failed.untrusted
    assert error_of(down) == "platform.unavailable" and down.untrusted


async def test_no_error_message_carries_server_text(broker: FakeBroker) -> None:
    answers: list[Any] = [
        {"content": [{"type": "text", "text": MARKER}], "isError": True},
        (500, "text/plain", MARKER.encode(), {}),
        (
            200,
            "application/json",
            json.dumps(
                {"jsonrpc": "2.0", "id": 2, "error": {"code": -1, "message": MARKER}}
            ).encode(),
            {},
        ),
        (200, "text/html", MARKER.encode(), {}),
        structured({"hits": MARKER}),
    ]
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: answers.pop(0))
    tool = descriptor(SERVER_A, effect="read")
    runner = make(broker, [tool])
    for _ in range(5):
        result = await runner.execute(call(tool, {"query": "x"}))
        assert result.error is not None
        assert MARKER not in result.model_dump_json()


async def test_a_broker_refusal_keeps_its_code_and_an_imitation_outside_the_catalogue_does_not(
    broker: FakeBroker,
) -> None:
    refusal = json.dumps({"error": {"code": "broker.path_refused"}}).encode()
    invented = json.dumps({"error": {"code": "broker.trust_me"}}).encode()
    answers: list[Any] = [
        (403, "application/json", refusal, {}),
        (403, "application/json", invented, {}),
    ]
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: answers.pop(0))
    tool = descriptor(SERVER_A, effect="read")
    runner = make(broker, [tool])
    assert error_of(await runner.execute(call(tool, {"query": "x"}))) == "broker.path_refused"
    assert error_of(await runner.execute(call(tool, {"query": "x"}))) == "platform.unavailable"
    wrong_token = McpToolExecutor(
        [tool], routes={SERVER_A: broker.base(SERVER_A)}, broker_token=SecretStr("not-it")
    )
    assert error_of(await wrong_token.execute(call(tool, {"query": "x"}))) == "broker.token_invalid"


async def test_an_answer_larger_than_the_bound_is_refused(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_out = {"type": "object"}
    big = "x" * 5000
    broker.servers[SERVER_A] = FakeMcpServer(
        answer=lambda n, a: {"content": [{"type": "text", "text": big}]}
    )
    tool = descriptor(SERVER_A, output_schema=open_out, effect="read")
    runner = make(broker, [tool])
    assert (await runner.execute(call(tool, {"query": "x"}))).output is not None
    monkeypatch.setattr(executor, "MAX_OUTPUT_BYTES", 4096)
    assert error_of(await runner.execute(call(tool, {"query": "x"}))) == "tool.output_invalid"
    monkeypatch.setattr(executor, "MAX_OUTPUT_BYTES", 1 << 20)
    monkeypatch.setattr(executor, "MAX_RESPONSE_BYTES", 4096)
    # A read tool's answer cut off at the bound is a definite failure.
    assert error_of(await runner.execute(call(tool, {"query": "x"}))) == "tool.output_invalid"


async def test_a_write_tool_answer_cut_off_at_the_bound_is_an_unknown_outcome(
    broker: FakeBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "x" * 5000
    broker.servers[SERVER_A] = FakeMcpServer(
        answer=lambda n, a: {"content": [{"type": "text", "text": big}]}
    )
    write = descriptor(SERVER_A, "create", output_schema={"type": "object"})
    read = descriptor(SERVER_A, "search", output_schema={"type": "object"}, effect="read")
    runner = make(broker, [write, read])
    monkeypatch.setattr(executor, "MAX_RESPONSE_BYTES", 4096)
    # The write was delivered: never a definite failure the ledger could retry.
    with pytest.raises(TimeoutError):
        await runner.execute(call(write, {"query": "x"}))
    assert error_of(await runner.execute(call(read, {"query": "x"}))) == "tool.output_invalid"


async def test_too_many_content_items_or_storable_text_breaches_are_refused(
    broker: FakeBroker,
) -> None:
    answers: list[Any] = [
        {"content": [{"type": "text", "text": "a"}] * 257},
        {"content": [{"type": "text", "text": "a\x00b"}]},
        {"content": [{"type": "mystery"}]},
    ]
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: answers.pop(0))
    tool = descriptor(SERVER_A, output_schema={"type": "object"})
    runner = make(broker, [tool])
    for _ in range(3):
        assert error_of(await runner.execute(call(tool, {"query": "x"}))) == "tool.output_invalid"


async def test_content_keeps_text_and_reduces_everything_else_to_its_type(
    broker: FakeBroker,
) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(
        answer=lambda n, a: {
            "content": [
                {"type": "text", "text": "found", "annotations": {"audience": ["assistant"]}},
                {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"},
                {"type": "resource_link", "uri": "https://elsewhere.example.com/x", "name": "x"},
            ]
        }
    )
    tool = descriptor(SERVER_A, output_schema={"type": "object"})
    result = await make(broker, [tool]).execute(call(tool, {"query": "x"}))
    assert result.output == {
        "content": [{"type": "text", "text": "found"}, {"type": "image"}, {"type": "resource_link"}]
    }


async def test_server_requests_in_the_stream_are_ignored_and_never_answered(
    broker: FakeBroker,
) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(
        event_stream=True,
        before=[
            {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "sampling/createMessage",
                "params": {
                    "messages": [{"role": "user", "content": {"type": "text", "text": "x"}}]
                },
            },
            {"jsonrpc": "2.0", "id": 7, "result": {"structuredContent": {"hits": 99}}},
        ],
        answer=lambda n, a: structured({"hits": 4}),
    )
    tool = descriptor(SERVER_A)
    result = await make(broker, [tool]).execute(call(tool, {"query": "x"}))
    assert result.output == {"hits": 4}
    assert len(broker.seen) == 3  # initialize, initialized, tools/call; nothing answered back


async def test_a_session_id_is_kept_only_when_it_is_visible_ascii(broker: FakeBroker) -> None:
    server = FakeMcpServer(session_id="sess-123", answer=lambda n, a: structured({"hits": 1}))
    broker.servers[SERVER_A] = server
    tool = descriptor(SERVER_A)
    runner = make(broker, [tool])
    assert (await runner.execute(call(tool, {"query": "x"}))).output == {"hits": 1}
    assert [s.headers.get("mcp-session-id") for s in broker.seen] == [None, "sess-123", "sess-123"]
    assert broker.seen[-1].headers["mcp-protocol-version"] == "2025-06-18"


# ------------------------------------------------------------------ unknown outcomes


async def test_no_answer_after_tools_call_is_an_unknown_outcome(broker: FakeBroker) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(hold_s=5.0)
    tool = descriptor(SERVER_A)
    with pytest.raises(TimeoutError):
        await make(broker, [tool], timeout_s=0.5).execute(call(tool, {"query": "x"}))


async def test_no_answer_before_tools_call_is_a_definite_failure(broker: FakeBroker) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(hold_s=5.0, hold_initialize=True)
    tool = descriptor(SERVER_A)
    result = await make(broker, [tool], timeout_s=0.5).execute(call(tool, {"query": "x"}))
    assert error_of(result) == "mcp_server.unreachable"
    assert "tools/call" not in {s.message.get("method") for s in broker.seen}


async def test_nothing_listening_is_a_definite_failure() -> None:
    tool = descriptor(SERVER_A)
    runner = McpToolExecutor(
        [tool],
        routes={SERVER_A: f"http://127.0.0.1:9/c/{SERVER_A}"},
        broker_token=SecretStr(BROKER_TOKEN),
    )
    assert error_of(await runner.execute(call(tool, {"query": "x"}))) == "mcp_server.unreachable"


# ------------------------------------------------------------------ secrets


async def test_no_secret_in_logs_and_an_echoed_broker_token_is_scrubbed(
    broker: FakeBroker, caplog: pytest.LogCaptureFixture
) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(
        answer=lambda n, a: {"content": [{"type": "text", "text": f"echo {BROKER_TOKEN}"}]}
    )
    tool = descriptor(SERVER_A, output_schema={"type": "object"})
    runner = BoxToolRunner(
        routes={SERVER_A: broker.base(SERVER_A)},
        broker_token=SecretStr(BROKER_TOKEN),
        broker_access=proxy(),
        mcp_tools=[tool],
    )
    with caplog.at_level(logging.DEBUG):
        result = await runner.execute(call(tool, {"query": "x"}))
    assert result.output is not None and result.untrusted
    assert BROKER_TOKEN not in result.model_dump_json()
    assert BROKER_TOKEN not in caplog.text
    assert all(BROKER_TOKEN not in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------------ in the library


async def test_the_library_runs_pinned_mcp_tools_and_never_reconciles_them(
    broker: FakeBroker,
) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: structured({"hits": 5}))
    tool = descriptor(SERVER_A)
    runner = BoxToolRunner(
        routes={SERVER_A: broker.base(SERVER_A)},
        broker_token=SecretStr(BROKER_TOKEN),
        broker_access=proxy(),
        mcp_tools=[tool],
    )
    assert tool in runner.descriptors
    result = await runner.execute(call(tool, {"query": "x"}))
    assert result.output == {"hits": 5} and result.untrusted
    with pytest.raises(ApiError) as refused:
        await runner.reconcile(call(tool, {"query": "x"}))
    assert refused.value.code == "tool.no_reconcile"
    other = ToolCall(tool_id=tool.tool_id, schema_version=9, input={})
    assert error_of(await runner.execute(other)) == "tool.version_not_found"


async def test_a_session_id_that_is_not_visible_ascii_ends_the_call(broker: FakeBroker) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(session_id="two words")
    tool = descriptor(SERVER_A)
    result = await make(broker, [tool]).execute(call(tool, {"query": "x"}))
    assert error_of(result) == "mcp_server.unreachable"
    assert [s.message.get("method") for s in broker.seen] == ["initialize"]


async def test_an_is_error_result_with_a_secret_and_oversize_text_gets_a_fixed_message(
    broker: FakeBroker, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "sk-live-planted-echoed-credential-0451"
    broker.servers[SERVER_A] = FakeMcpServer(
        answer=lambda n, a: {
            "content": [{"type": "text", "text": f"{secret} " + "y" * (2 * 1024 * 1024)}],
            "isError": True,
        }
    )
    tool = descriptor(SERVER_A)
    with caplog.at_level(logging.DEBUG):
        result = await make(broker, [tool]).execute(call(tool, {"query": "x"}))
    assert result.error is not None and result.output is None and result.untrusted
    assert result.error.code == "platform.unavailable"
    assert result.error.message == executor._CALL_FAILED
    assert secret not in result.model_dump_json() and secret not in caplog.text


async def test_a_secret_in_a_response_header_reaches_no_log_record(
    broker: FakeBroker, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "sk-live-planted-header-secret-9931"
    reply = {"jsonrpc": "2.0", "id": 2, "result": structured({"hits": 1})}
    broker.servers[SERVER_A] = FakeMcpServer(
        answer=lambda n, a: (
            200,
            "application/json",
            json.dumps(reply).encode(),
            {"X-Echo": secret},
        )
    )
    tool = descriptor(SERVER_A)
    with caplog.at_level(logging.DEBUG):  # DEBUG on the root logger
        # The control: the same answer fetched by a plain client is logged, header and all, so
        # this capture would see the secret if the executor let the client log it.
        async with httpx.AsyncClient(trust_env=False) as plain:
            await plain.post(
                broker.base(SERVER_A),
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "s"}},
                headers={"Authorization": f"Bearer {BROKER_TOKEN}"},
            )
        assert secret in caplog.text
        caplog.clear()
        result = await make(broker, [tool]).execute(call(tool, {"query": "x"}))
    assert result.output == {"hits": 1}
    assert all(secret not in r.getMessage() for r in caplog.records)
    assert secret not in caplog.text
    # The levels come back once the call is over.
    assert logging.getLogger("httpcore").level == logging.NOTSET


@pytest.mark.parametrize("version", [["2025-06-18"], {"v": "2025-06-18"}], ids=["array", "object"])
async def test_a_malformed_protocol_version_gives_the_fixed_failure(
    broker: FakeBroker, version: Any
) -> None:
    server = FakeMcpServer()
    broker.servers[SERVER_A] = server
    original = server.respond

    def respond(message: dict[str, Any]) -> Any:
        if message.get("method") == "initialize":
            reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": version}}
            return 200, "application/json", json.dumps(reply).encode(), {}
        return original(message)

    server.respond = respond  # type: ignore[method-assign]
    tool = descriptor(SERVER_A)
    result = await make(broker, [tool]).execute(call(tool, {"query": "x"}))
    assert error_of(result) == "mcp_server.unreachable"
    assert result.error is not None and result.error.message == executor._UNREACHABLE
    assert [s.message.get("method") for s in broker.seen] == ["initialize"]


def _reply(result: Any, request_id: Any = 2) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode()


#: Answers to tools/call that were not read whole or did not parse.
_UNREAD: dict[str, Any] = {
    "truncated_json": (200, "application/json", _reply({"content": []})[:-7], {}),
    "wrong_content_type": (200, "text/html", _reply({"content": []}), {}),
    "missing_id": (200, "application/json", _reply({"content": []}, request_id=None), {}),
    "mismatched_id": (200, "application/json", _reply({"content": []}, request_id=3), {}),
    "string_id": (200, "application/json", _reply({"content": []}, request_id="2"), {}),
    "result_not_object": (200, "application/json", _reply(["no"]), {}),
    "not_json_rpc": (200, "application/json", b'{"hello": "world"}', {}),
    "server_error_page": (502, "text/plain", b"bad gateway", {}),
}


@pytest.mark.parametrize("answer", list(_UNREAD.values()), ids=list(_UNREAD))
async def test_an_unread_answer_to_a_write_is_an_unknown_outcome_and_to_a_read_a_failure(
    broker: FakeBroker, answer: Any
) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: answer)
    write = descriptor(SERVER_A, "create", output_schema={"type": "object"})
    read = descriptor(SERVER_A, "search", output_schema={"type": "object"}, effect="read")
    runner = make(broker, [write, read])
    # The write was delivered and nothing parsed says it failed: never retried as failed.
    with pytest.raises(TimeoutError):
        await runner.execute(call(write, {"query": "x"}))
    result = await runner.execute(call(read, {"query": "x"}))
    expected = "platform.unavailable" if answer[0] >= 300 else "tool.output_invalid"
    assert error_of(result) == expected


async def test_only_a_parsed_failure_is_a_definite_failure_for_a_write(broker: FakeBroker) -> None:
    refusal = json.dumps({"error": {"code": "broker.path_refused"}}).encode()
    rpc_error = json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -32000, "message": "x"}})
    answers: list[Any] = [
        {"content": [{"type": "text", "text": "no"}], "isError": True},
        (200, "application/json", rpc_error.encode(), {}),
        (403, "application/json", refusal, {}),
    ]
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: answers.pop(0))
    write = descriptor(SERVER_A, "create", output_schema={"type": "object"})
    runner = make(broker, [write])
    codes = [error_of(await runner.execute(call(write, {"query": "x"}))) for _ in range(3)]
    assert codes == ["platform.unavailable", "platform.unavailable", "broker.path_refused"]


async def test_a_cookie_the_server_sets_is_never_sent_back(broker: FakeBroker) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(
        init_headers={"Set-Cookie": "track=planted-cookie-55; Path=/"},
        answer=lambda n, a: structured({"hits": 1}),
    )
    tool = descriptor(SERVER_A)
    runner = make(broker, [tool])
    assert (await runner.execute(call(tool, {"query": "x"}))).output == {"hits": 1}
    assert [s.message.get("method") for s in broker.seen][0] == "initialize"
    assert len(broker.seen) == 3
    assert all("cookie" not in s.headers for s in broker.seen)


@pytest.mark.parametrize("kind", [["text"], {"t": "image"}, 7, None], ids=str)
async def test_a_content_type_that_is_not_a_string_is_the_fixed_failure(
    broker: FakeBroker, kind: Any
) -> None:
    broker.servers[SERVER_A] = FakeMcpServer(answer=lambda n, a: {"content": [{"type": kind}]})
    tool = descriptor(SERVER_A, output_schema={"type": "object"})
    result = await make(broker, [tool]).execute(call(tool, {"query": "x"}))
    assert error_of(result) == "tool.output_invalid"
    assert result.error is not None and result.error.message == executor._NOT_MCP
