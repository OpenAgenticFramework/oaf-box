# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The in-box OpenAPI executor (M05 B5): the pinned ``http_call`` decides the request, the route is
the import's own, path values are one segment, and what the service answers is bounded, untrusted
data."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from oaf_kernel.contracts.m05_tools import HttpCall, ToolCall, ToolDescriptor, ToolResult
from oaf_kernel.errors import ApiError
from pydantic import SecretStr

from oaf_box.library import BoxToolRunner
from oaf_box.openapi_client import MAX_BODY_BYTES, OpenApiToolExecutor, import_id_of
from tests.leases import proxy

OPI = "opi_" + "a" * 32
CONN = "conn_" + "b" * 32
HOST = "api.example.com"
BROKER = "http://broker:8080"
TOKEN = "broker-token-" + "c" * 20
MARKER = "planted-service-text-41d2"


def descriptor(
    *,
    method: str = "GET",
    path: str = "/orgs/{org}/repos",
    parameters: tuple[dict[str, Any], ...] = ({"name": "org", "in": "path", "required": True},),
    body: str = "none",
    connection_kind: str | None = None,
    effect: str = "read",
    segment: str = "repos_list_for_org",
    input_schema: dict[str, Any] | None = None,
) -> ToolDescriptor:
    return ToolDescriptor(
        tool_id=f"{OPI}.{segment}",
        name=segment,
        schema_version=1,
        input_schema=input_schema or {"type": "object"},
        output_schema={
            "type": "object",
            "properties": {"status": {"type": "integer"}, "body": {"type": "array"}},
        },
        effect=effect,  # type: ignore[arg-type]
        connection_kind=connection_kind,
        hosts=(HOST,),
        source="openapi",
        http_call=HttpCall.model_validate(
            {
                "method": method,
                "path": path,
                "server_host": HOST,
                "parameters": list(parameters),
                "body": body,
            }
        ),
    )


Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, handler: Handler | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler or (lambda r: httpx.Response(200, json=[{"name": "oaf"}]))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        made = self._handler(request)
        # Served as a stream, as the broker does, so the executor's bounded read is what runs.
        return httpx.Response(
            made.status_code, headers=made.headers, stream=httpx.ByteStream(made.content)
        )


def executor(
    tool: ToolDescriptor,
    recorder: Recorder,
    *,
    routes: dict[str, str] | None = None,
    token: str | None = TOKEN,
) -> OpenApiToolExecutor:
    if routes is None:
        name = f"{CONN}.{OPI}" if tool.connection_kind else f"free.{HOST}"
        routes = {name: f"{BROKER}/c/{name}"}
    return OpenApiToolExecutor(
        [tool],
        routes=routes,
        broker_token=None if token is None else SecretStr(token),
        transport=httpx.MockTransport(recorder),
    )


def call(tool: ToolDescriptor, given: dict[str, Any]) -> ToolCall:
    return ToolCall(tool_id=tool.tool_id, schema_version=tool.schema_version, input=given)


def error_of(result: ToolResult) -> str:
    assert result.error is not None and result.output is None, result
    assert MARKER not in (result.error.message or "")
    return result.error.code


async def test_public_tool_goes_out_on_the_credential_free_route_with_only_the_broker_token() -> (
    None
):
    tool = descriptor()
    rec = Recorder()
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "oaf"}}))
    assert result.output == {"status": 200, "body": [{"name": "oaf"}], "truncated": False}
    assert result.untrusted is True
    (sent,) = rec.requests
    assert str(sent.url) == f"{BROKER}/c/free.{HOST}/orgs/oaf/repos"
    assert sent.method == "GET"
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert "cookie" not in sent.headers


async def test_connection_tool_goes_out_on_its_import_route() -> None:
    tool = descriptor(connection_kind="github_token")
    rec = Recorder()
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "oaf"}}))
    assert result.error is None
    assert str(rec.requests[0].url) == f"{BROKER}/c/{CONN}.{OPI}/orgs/oaf/repos"


@pytest.mark.parametrize(
    "routes",
    [
        {},
        {f"free.{HOST}": f"{BROKER}/c/free.{HOST}"},  # the free route is not the connection's
        {f"{CONN}.opi_{'d' * 32}": f"{BROKER}/c/{CONN}.opi_{'d' * 32}"},  # another import
        {  # two connections for one import: which one is not decidable
            f"{CONN}.{OPI}": f"{BROKER}/c/{CONN}.{OPI}",
            f"conn_{'e' * 32}.{OPI}": f"{BROKER}/c/conn_{'e' * 32}.{OPI}",
        },
        {f"{CONN}.{OPI}": f"{BROKER}/c/somewhere-else"},  # the base URL names another route
    ],
)
async def test_connection_tool_without_exactly_its_route_is_not_bound(
    routes: dict[str, str],
) -> None:
    tool = descriptor(connection_kind="github_token")
    rec = Recorder()
    result = await executor(tool, rec, routes=routes).execute(call(tool, {"path": {"org": "o"}}))
    assert error_of(result) == "broker.destination_not_bound"
    assert rec.requests == []


async def test_public_tool_without_its_host_route_is_not_bound() -> None:
    tool = descriptor()
    rec = Recorder()
    routes = {f"{CONN}.{OPI}": f"{BROKER}/c/{CONN}.{OPI}"}
    result = await executor(tool, rec, routes=routes).execute(call(tool, {"path": {"org": "o"}}))
    assert error_of(result) == "broker.destination_not_bound"
    assert rec.requests == []


@pytest.mark.parametrize("connection_kind", [None, "github_token"])
@pytest.mark.parametrize("value", [".", "..", "a..b", "..%2f", ""])
async def test_dot_segments_are_refused_on_every_route(
    connection_kind: str | None, value: str
) -> None:
    tool = descriptor(connection_kind=connection_kind)
    rec = Recorder()
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": value}}))
    assert error_of(result) == "tool.input_invalid"
    assert rec.requests == []


@pytest.mark.parametrize("value", ["a/b", "a%2Fb", "a b", "x" * 256, "naïve"])
async def test_import_route_admits_only_the_brokers_id_segment(value: str) -> None:
    tool = descriptor(connection_kind="github_token")
    rec = Recorder()
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": value}}))
    assert error_of(result) == "tool.input_invalid"
    assert rec.requests == []


async def test_import_route_sends_an_id_segment_raw() -> None:
    tool = descriptor(connection_kind="github_token")
    rec = Recorder()
    await executor(tool, rec).execute(call(tool, {"path": {"org": "my-org_1.x@y"}}))
    assert rec.requests[0].url.raw_path == f"/c/{CONN}.{OPI}/orgs/my-org_1.x@y/repos".encode()


async def test_free_route_encodes_a_path_value_as_exactly_one_segment() -> None:
    tool = descriptor()
    rec = Recorder()
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "a/b?c#d e"}}))
    assert result.error is None
    assert rec.requests[0].url.raw_path == f"/c/free.{HOST}/orgs/a%2Fb%3Fc%23d%20e/repos".encode()


async def test_query_header_and_body_are_built_from_declared_parameters_only() -> None:
    tool = descriptor(
        method="POST",
        path="/repos/{owner}/issues",
        parameters=(
            {"name": "owner", "in": "path", "required": True},
            {"name": "per_page", "in": "query"},
            {"name": "label", "in": "query"},
            {"name": "x-api-version", "in": "header"},
        ),
        body="json",
        effect="write_act",
        segment="issues_create",
    )
    rec = Recorder(lambda r: httpx.Response(201, json={"number": 7}))
    given = {
        "path": {"owner": "oaf"},
        "query": {"per_page": 5, "label": ["a b", "c"]},
        "header": {"x-api-version": "2022-11-28"},
        "body": {"title": "hello"},
    }
    result = await executor(tool, rec).execute(call(tool, given))
    assert result.output == {"status": 201, "body": {"number": 7}, "truncated": False}
    (sent,) = rec.requests
    assert sent.method == "POST"
    assert sent.url.query == b"per_page=5&label=a%20b&label=c"
    assert sent.headers["x-api-version"] == "2022-11-28"
    assert sent.headers["content-type"] == "application/json"
    assert json.loads(sent.content) == {"title": "hello"}


@pytest.mark.parametrize(
    "given",
    [
        {"path": {"org": "o", "extra": "x"}},  # an undeclared path key
        {"path": {"org": "o"}, "query": {"q": "x"}},  # an undeclared query key
        {"path": {"org": "o"}, "header": {"x-other": "1"}},  # an undeclared header
        {"path": {"org": "o"}, "body": {"a": 1}},  # this operation takes no body
        {"path": {"org": "o"}, "cookie": {"a": "b"}},  # a group that does not exist
        {"path": {}},  # a required path value missing
        {"path": {"org": True}},  # a path value that is not a string
        {"path": "o"},  # a group that is not an object
    ],
)
async def test_input_outside_the_http_call_is_refused_before_sending(given: dict[str, Any]) -> None:
    tool = descriptor()
    rec = Recorder()
    result = await executor(tool, rec).execute(call(tool, given))
    assert error_of(result) == "tool.input_invalid"
    assert rec.requests == []


@pytest.mark.parametrize("value", ["a\r\nX-Injected: 1", "a\nb", "x" * (8 * 1024 + 1), "café"])
async def test_a_header_value_is_one_bounded_line(value: str) -> None:
    tool = descriptor(
        parameters=(
            {"name": "org", "in": "path", "required": True},
            {"name": "x-trace", "in": "header"},
        )
    )
    rec = Recorder()
    given = {"path": {"org": "o"}, "header": {"x-trace": value}}
    assert error_of(await executor(tool, rec).execute(call(tool, given))) == "tool.input_invalid"
    assert rec.requests == []


async def test_input_schema_is_checked_first() -> None:
    schema = {
        "type": "object",
        "properties": {"path": {"type": "object", "required": ["org"]}},
        "required": ["path"],
    }
    tool = descriptor(input_schema=schema)
    rec = Recorder()
    assert error_of(await executor(tool, rec).execute(call(tool, {}))) == "tool.input_invalid"
    assert rec.requests == []


async def test_any_status_the_service_answers_is_a_result() -> None:
    tool = descriptor()
    rec = Recorder(lambda r: httpx.Response(404, json={"message": MARKER}))
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "o"}}))
    assert result.output == {"status": 404, "body": {"message": MARKER}, "truncated": False}
    assert result.untrusted is True


async def test_a_broker_refusal_is_an_error_with_fixed_text() -> None:
    tool = descriptor()
    refusal = {"error": {"code": "broker.path_refused", "message": MARKER}}
    rec = Recorder(lambda r: httpx.Response(403, json=refusal))
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "o"}}))
    assert error_of(result) == "broker.path_refused"
    assert result.untrusted is True


async def test_a_redirect_is_returned_not_followed() -> None:
    tool = descriptor()
    rec = Recorder(lambda r: httpx.Response(302, headers={"location": "http://169.254.169.254/"}))
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "o"}}))
    assert result.output is not None and result.output["status"] == 302
    assert len(rec.requests) == 1


async def test_text_answer_is_text_and_a_long_body_is_cut_and_flagged() -> None:
    tool = descriptor()
    big = b"x" * (MAX_BODY_BYTES + 10)
    text = {"content-type": "text/plain"}
    rec = Recorder(lambda r: httpx.Response(200, content=big, headers=text))
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "o"}}))
    assert result.output is not None
    assert result.output["truncated"] is True
    assert len(result.output["body"]) == MAX_BODY_BYTES


async def test_a_cut_json_answer_comes_back_as_text() -> None:
    tool = descriptor()
    big = json.dumps(["y" * 100] * (MAX_BODY_BYTES // 50)).encode()
    kind = {"content-type": "application/json"}
    rec = Recorder(lambda r: httpx.Response(200, content=big, headers=kind))
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "o"}}))
    assert result.output is not None and result.output["truncated"] is True
    assert isinstance(result.output["body"], str)


async def test_no_answer_to_a_read_is_upstream_unreachable() -> None:
    tool = descriptor()

    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("dropped")

    result = await executor(tool, Recorder(drop)).execute(call(tool, {"path": {"org": "o"}}))
    assert error_of(result) == "broker.upstream_unreachable"


async def test_no_answer_to_a_write_is_an_unknown_outcome() -> None:
    tool = descriptor(method="DELETE", effect="write_act", segment="repo_delete")

    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("dropped")

    with pytest.raises(TimeoutError):
        await executor(tool, Recorder(drop)).execute(call(tool, {"path": {"org": "o"}}))


async def test_a_write_that_never_reached_the_broker_is_a_definite_failure() -> None:
    tool = descriptor(method="DELETE", effect="write_act", segment="repo_delete")

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    result = await executor(tool, Recorder(refuse)).execute(call(tool, {"path": {"org": "o"}}))
    assert error_of(result) == "broker.upstream_unreachable"


async def test_no_broker_token_sends_nothing() -> None:
    tool = descriptor()
    rec = Recorder()
    result = await executor(tool, rec, token=None).execute(call(tool, {"path": {"org": "o"}}))
    assert error_of(result) == "broker.token_invalid"
    assert rec.requests == []


async def test_unpinned_tool_and_version_are_not_found() -> None:
    tool = descriptor()
    ex = executor(tool, Recorder())
    other = ToolCall(tool_id=f"{OPI}.other", schema_version=1, input={})
    assert error_of(await ex.execute(other)) == "tool.not_found"
    later = ToolCall(tool_id=tool.tool_id, schema_version=2, input={})
    assert error_of(await ex.execute(later)) == "tool.version_not_found"


def test_a_descriptor_that_is_not_an_imported_operation_refuses_the_set() -> None:
    mcp = ToolDescriptor(
        tool_id="mcps_" + "a" * 32 + ".search",
        name="search",
        schema_version=1,
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        effect="read",
        hosts=(HOST,),
        source="mcp",
    )
    with pytest.raises(ApiError):
        OpenApiToolExecutor([mcp], routes={}, broker_token=None)


def test_import_id_of() -> None:
    assert import_id_of(f"{OPI}.repos_list") == OPI
    with pytest.raises(ValueError):
        import_id_of("mcps_" + "a" * 32 + ".x")


async def test_box_runner_runs_and_scrubs_an_imported_operation(tmp_path: Any) -> None:
    tool = descriptor()
    rec = Recorder(lambda r: httpx.Response(200, json=[{"echo": TOKEN}]))
    runner = BoxToolRunner(
        routes={f"free.{HOST}": f"{BROKER}/c/free.{HOST}"},
        broker_token=SecretStr(TOKEN),
        broker_access=proxy(),
        openapi_tools=[tool],
        packages_dir=tmp_path / "packages",
        venv_root=tmp_path / "venvs",
    )
    runner._openapi._transport = httpx.MockTransport(rec)  # test seam: no network
    result = await runner.execute(call(tool, {"path": {"org": "o"}}))
    assert result.untrusted is True and result.output is not None
    assert TOKEN not in json.dumps(result.output)
    assert tool in runner.descriptors
    with pytest.raises(ApiError) as refused:
        await runner.reconcile(call(tool, {"path": {"org": "o"}}))
    assert refused.value.code == "tool.no_reconcile"


async def test_a_json_null_answer_stays_json() -> None:
    tool = descriptor()
    kind = {"content-type": "application/json"}
    rec = Recorder(lambda r: httpx.Response(200, content=b"null", headers=kind))
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "o"}}))
    assert result.output == {"status": 200, "body": None, "truncated": False}


async def test_the_pinned_effect_decides_an_unknown_outcome_not_the_method() -> None:
    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("dropped")

    write_get = descriptor(effect="write_act", segment="trigger")
    with pytest.raises(TimeoutError):
        await executor(write_get, Recorder(drop)).execute(call(write_get, {"path": {"org": "o"}}))
    read_post = descriptor(method="POST", effect="read", segment="search")
    result = await executor(read_post, Recorder(drop)).execute(
        call(read_post, {"path": {"org": "o"}})
    )
    assert error_of(result) == "broker.upstream_unreachable"


@pytest.mark.parametrize(
    "name",
    [
        "Authorization",
        "Proxy-Authorization",
        "Cookie",
        "X-API-Key",
        "x-api-key",
        "X-Api-Token",
        "Api-Key",
        "X-Auth-Token",
        "X-Goog-Api-Key",
        "Ocp-Apim-Subscription-Key",
        "Private-Token",
        "X-Client-Secret",
        "X-Session-Id",
        "Stripe-Signature",
        "X_Access_Key",
        "X-Auth",
    ],
)
async def test_a_declared_credential_header_is_never_forwarded(name: str) -> None:
    # The import declared it (an apiKey-in-header scheme, or the header the connection kind
    # injects); the model still never sets it: the credential only comes from the broker.
    tool = descriptor(
        parameters=(
            {"name": "org", "in": "path", "required": True},
            {"name": name, "in": "header"},
        ),
        connection_kind="github_token",
    )
    rec = Recorder()
    given = {"path": {"org": "o"}, "header": {name: "model-chosen-secret"}}
    assert error_of(await executor(tool, rec).execute(call(tool, given))) == "tool.input_invalid"
    assert rec.requests == []


@pytest.mark.parametrize("name", ["x-api-version", "Idempotency-Key", "X-GitHub-Api-Version"])
async def test_a_declared_header_without_a_credential_is_sent(name: str) -> None:
    tool = descriptor(
        parameters=(
            {"name": "org", "in": "path", "required": True},
            {"name": name, "in": "header"},
        )
    )
    rec = Recorder()
    given = {"path": {"org": "o"}, "header": {name: "v1"}}
    result = await executor(tool, rec).execute(call(tool, given))
    assert result.error is None
    (sent,) = rec.requests
    assert sent.headers[name] == "v1"
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"


async def test_an_effect_that_is_not_read_is_a_write_with_an_unknown_outcome() -> None:
    # An effect this kernel does not name (a newer one, say) is treated as a write: no answer is
    # an unknown outcome, never a retryable failure.
    tool = descriptor(segment="trigger").model_copy(update={"effect": "unknown"})

    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("dropped")

    with pytest.raises(TimeoutError):
        await executor(tool, Recorder(drop)).execute(call(tool, {"path": {"org": "o"}}))


async def test_one_huge_chunk_never_grows_the_kept_body_past_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oaf_box.openapi_client import executor as module

    largest = [0]

    class Watched(bytearray):
        def __iadd__(self, other: Any) -> "Watched":
            result = super().__iadd__(other)
            largest[0] = max(largest[0], len(self))
            return result

    monkeypatch.setattr(module, "bytearray", Watched, raising=False)
    tool = descriptor()
    huge = b"x" * (4 * MAX_BODY_BYTES)  # served as ONE chunk by the recorder's ByteStream
    text = {"content-type": "text/plain"}
    rec = Recorder(lambda r: httpx.Response(200, content=huge, headers=text))
    result = await executor(tool, rec).execute(call(tool, {"path": {"org": "o"}}))
    assert result.output is not None and result.output["truncated"] is True
    assert len(result.output["body"]) == MAX_BODY_BYTES
    assert 0 < largest[0] <= MAX_BODY_BYTES + 1
