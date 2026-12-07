# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``McpToolExecutor``: one imported MCP tool call, through the server's broker route only.

**What is pinned decides, never the server.** The executor is built with the run's pinned
descriptors (``source == "mcp"``, oaf-api#44's snapshot rows) and nothing else: it never sends
``tools/list``, so a server that changes a schema, adds a tool or renames one after the pin changes
nothing a pinned agent accepts. A call names a pinned ``(tool_id, schema_version)``; anything else
is ``tool.not_found`` or ``tool.version_not_found`` before any request.

**One call**, in this order:

1. validate the input against the pinned ``input_schema`` (``tool.input_invalid``), through a
   registry that fetches nothing (``NO_RETRIEVAL``): a ``$ref`` is resolved inside the schema or
   not at all;
2. take the server's route, named for the server's id (``mcps_<32 hex>``, the part of the tool id
   before its first ``.``), from the run's routes, and check the base URL names that route
   (``.../c/mcps_<32 hex>``); ``broker.destination_not_bound`` otherwise, before any request;
3. ``initialize``, ``notifications/initialized`` and ``tools/call`` over streamable HTTP, each a
   ``POST`` to that one base URL with the **broker token** as the only credential. The broker
   swaps it for the connection's secret on the way out (ADR 0019): the MCP server's credential is
   never in the box, and this class has no way to be given one. ``tools/call`` names the tool by
   its pinned MCP ``name`` and carries the idempotency key as ``_meta["oaf/idempotency_key"]``
   only when the pinned descriptor accepts one (ADR 0002 rule 8);
4. read the answer, at most ``MAX_RESPONSE_BYTES``, as JSON or as an event stream, and keep only
   the JSON-RPC response to this ``tools/call``;
5. shape the output: ``structuredContent`` when the server gave it, else ``{"content": [...]}``
   with the text items kept and every other item reduced to its type; then validate it against the
   pinned ``output_schema`` (``tool.output_invalid``) and bound it to ``MAX_OUTPUT_BYTES``.

**Server output is untrusted data and stays out of the call path.** Every result of an MCP tool,
success or error, is ``untrusted``. Nothing the server answers picks a route, a tool, a schema or
a header beyond the two MCP itself defines for the same server (its ``Mcp-Session-Id``, checked to
be visible ASCII, and a protocol version from a fixed list). A server's requests and
notifications inside the stream are ignored, never answered; redirects are not followed and no
proxy setting is read. No error message carries server text: every message is fixed, and a
validation error names only the schema rule that failed.

**Failures are results**, never raised, with one exception: once ``tools/call`` has been sent, a
call that gets no complete answer (a timeout, a dropped connection) raises ``TimeoutError``,
because the tool may or may not have taken effect, and only the caller, through M9's ledger, can
say what happens next (the library's rule; an imported tool has no reconcile check, M05
amendment 5).

For a write/act tool, **any** answer to ``tools/call`` that is not read whole or does not parse
is an unknown outcome too: cut off at ``MAX_RESPONSE_BYTES``, truncated or malformed JSON, a
content type that is neither JSON nor an event stream, no JSON-RPC response with this call's id,
a ``result`` that is not an object, or a non-2xx that is not a broker refusal. The write was
delivered and nothing parsed says it failed. Only a broker refusal, a JSON-RPC ``error`` or an
``isError`` result is a definite failure. A read tool's unread answer is ``tool.output_invalid``.
A parsed result whose output fails its pinned schema or bounds is ``tool.output_invalid`` for
either effect: the server answered, so the outcome is known.

This module logs nothing, and while a call runs it holds the HTTP client's loggers (``httpx``,
``httpcore``) at WARNING: at DEBUG they log every response header, which the server chooses.
"""

import asyncio
import http.cookiejar
import json
import logging
import re
import time
import urllib.parse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version
from typing import Any

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from oaf_kernel.contracts.m05_tools import (
    ERROR_CODES,
    ToolCall,
    ToolDescriptor,
    ToolError,
    ToolResult,
)
from oaf_kernel.errors import ApiError, UnknownErrorCode, assert_known_code
from pydantic import SecretStr
from referencing import Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from oaf_box import schemas

__all__ = [
    "CALL_TIMEOUT_S",
    "IDEMPOTENCY_META_KEY",
    "KNOWN_PROTOCOL_VERSIONS",
    "MAX_CONTENT_ITEMS",
    "MAX_OUTPUT_BYTES",
    "MAX_RESPONSE_BYTES",
    "NO_RETRIEVAL",
    "PROTOCOL_VERSION",
    "McpToolExecutor",
    "pinned_validator",
    "server_route",
]

#: The MCP revision this client speaks first (streamable HTTP).
PROTOCOL_VERSION = "2025-06-18"
#: The revisions a server may answer ``initialize`` with; any other answer is ignored and
#: ``PROTOCOL_VERSION`` is sent.
KNOWN_PROTOCOL_VERSIONS = frozenset({"2025-06-18", "2025-03-26", "2024-11-05"})
#: The reserved ``_meta`` field the idempotency key travels in (ADR 0002 rule 8).
IDEMPOTENCY_META_KEY = "oaf/idempotency_key"
#: One call, all three requests, may take this long (the library's ``CALL_TIMEOUT_S``).
CALL_TIMEOUT_S = 300.0
#: The most of one answer read, as sent.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
#: The most a shaped output may be, as JSON.
MAX_OUTPUT_BYTES = 1024 * 1024
#: The most content items one result may carry.
MAX_CONTENT_ITEMS = 256
#: The most events read from one event stream.
MAX_EVENTS = 1_000
#: The deepest a pinned schema or an output may nest.
MAX_DEPTH = 64
#: The largest pinned schema (oaf-api's import bound).
MAX_SCHEMA_BYTES = 65_536

_SERVER_TOOL = re.compile(r"(mcps_[0-9a-f]{32})\.(.+)")
_MCP_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_SESSION_ID = re.compile(r"[\x21-\x7e]{1,256}")
_BROKER_CODE = re.compile(r"broker\.[a-z_]{1,64}")
_REFERENCE_KEYWORDS = frozenset({"$ref", "$dynamicRef", "$recursiveRef"})
_DIALECT = "https://json-schema.org/draft/2020-12/schema"
_CONTENT_TYPES = frozenset({"text", "image", "audio", "resource", "resource_link"})
_INITIALIZE_ID = 1
_CALL_ID = 2

_UNREACHABLE = "the MCP server could not be reached through its route"
_NOT_MCP = "the MCP server's answer is not one this client can read"
_CALL_FAILED = "the MCP server reported that the tool call failed"


def _client_version() -> str:
    try:
        return version("oaf-box")
    except PackageNotFoundError:  # pragma: no cover - only outside an installed tree
        return "0"


# ------------------------------------------------------------------ pinned schemas


#: The registry every pinned schema is validated with (``oaf_box.schemas``, shared with the tool
#: library): its ``retrieve`` refuses, so no URI a server named is ever looked up.
NO_RETRIEVAL = schemas.NO_RETRIEVAL


def pinned_validator(schema: Mapping[str, Any]) -> Draft202012Validator:
    """A 2020-12 validator for a pinned schema, over ``NO_RETRIEVAL``."""
    return schemas.validator(schema)


def _walk_schema(value: Any, refs: list[str], depth: int = 0) -> bool:
    """No keyword points outside the schema (``$ref``, ``$dynamicRef``, ``$recursiveRef`` only a
    local ``#…`` pointer, ``$id`` only a ``#…`` anchor, ``$schema`` only 2020-12), nesting bounded.
    Every reference found is added to ``refs``."""
    if depth > MAX_DEPTH:
        return False
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _REFERENCE_KEYWORDS or key == "$id":
                if not (isinstance(item, str) and item.startswith("#")):
                    return False
                if key in _REFERENCE_KEYWORDS:
                    refs.append(item)
            if key == "$schema" and item != _DIALECT:
                return False
            if not _walk_schema(item, refs, depth + 1):
                return False
    elif isinstance(value, list):
        return all(_walk_schema(item, refs, depth + 1) for item in value)
    return True


def _schema_ok(schema: Any) -> bool:
    """A pinned schema this executor validates with: an object schema, valid 2020-12, bounded,
    every reference local and resolvable without a fetch. oaf-api refuses anything else at import;
    this is the box's own check, so a descriptor that did not come through that import is refused
    too."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    refs: list[str] = []
    if not _walk_schema(schema, refs):
        return False
    try:
        if len(json.dumps(schema, separators=(",", ":"))) > MAX_SCHEMA_BYTES:
            return False
        Draft202012Validator.check_schema(schema)
        pinned_validator(schema).is_valid({})
        # Every reference resolves inside the schema, wherever it sits (validating ``{}`` does
        # not reach a reference under a property).
        resolver = NO_RETRIEVAL.with_resource(
            "", Resource.from_contents(schema, default_specification=DRAFT202012)
        ).resolver()
        for ref in refs:
            resolver.lookup(ref)
    except (SchemaError, Unresolvable, RecursionError, TypeError, ValueError):
        return False
    return True


def server_route(tool_id: str) -> str:
    """The broker route of an imported tool's server: its ``mcps_<32 hex>`` id, the part of the
    tool id before the first ``.`` (oaf-api's ``<mcps id>.<segment>``). ``ValueError`` for a tool
    id that does not name a server."""
    match = _SERVER_TOOL.fullmatch(tool_id)
    if match is None:
        raise ValueError("an imported MCP tool's id is <mcps id>.<name>")
    return match.group(1)


def _route_name(base: str) -> str:
    """The full route name a base URL names: what follows its last ``/c/``; empty if none."""
    path = urllib.parse.urlsplit(base).path.rstrip("/")
    _, sep, name = path.rpartition("/c/")
    return urllib.parse.unquote(name) if sep and "/" not in name else ""


# ------------------------------------------------------------------ logging

#: The HTTP client's loggers. At DEBUG, httpcore logs every response header it receives, and an
#: outside server chooses those, so a header could carry an echoed credential or any text into
#: the box's logs. They are held at WARNING while any MCP call is in flight.
QUIET_LOGGERS = ("httpx", "httpcore")
_QUIET_LEVEL = logging.WARNING
_quiet_depth = 0
_quiet_saved: dict[str, int] = {}


def _http_loggers() -> list[logging.Logger]:
    """The client's loggers and every one already created beneath them (a child with its own
    level would not inherit the parent's)."""
    names = {
        name
        for name in logging.Logger.manager.loggerDict
        if any(name == q or name.startswith(q + ".") for q in QUIET_LOGGERS)
    }
    return [logging.getLogger(name) for name in sorted(names | set(QUIET_LOGGERS))]


@contextmanager
def _quiet_http_logs() -> Iterator[None]:
    """Hold the HTTP client's loggers at WARNING or above while an MCP call runs. Counted, so
    calls that overlap on one event loop restore the levels only when the last one ends."""
    global _quiet_depth
    if _quiet_depth == 0:
        _quiet_saved.clear()
        for logger in _http_loggers():
            _quiet_saved[logger.name] = logger.level
            if logger.level < _QUIET_LEVEL:
                logger.setLevel(_QUIET_LEVEL)
    _quiet_depth += 1
    try:
        yield
    finally:
        _quiet_depth -= 1
        if _quiet_depth == 0:
            for name, level in _quiet_saved.items():
                logging.getLogger(name).setLevel(level)
            _quiet_saved.clear()


# ------------------------------------------------------------------ failures


class _Failure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


class _Unknown(Exception):
    """``tools/call`` was sent and no complete answer came back."""


def _schema_failure(validator: Draft202012Validator, value: Any, code: str) -> _Failure | None:
    side = "input" if code == "tool.input_invalid" else "output"
    rule = schemas.violation(validator, value)
    if rule is None:
        return None
    # The rule and, for an input, the schema's own names: never a key or value, which may be
    # outside content.
    detail = schemas.explain(validator, value) if side == "input" else ""
    return _Failure(code, schemas.message(side, rule, detail))


def _broker_code(status: int, body: bytes) -> str | None:
    """The broker's refusal code, when the answer is one: ``{"error": {"code": "broker.…"}}``,
    a catalogued code. Only that fixed vocabulary is ever read from a refusal's body."""
    if status < 400 or len(body) > 64 * 1024:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str) or _BROKER_CODE.fullmatch(code) is None:
        return None
    try:
        assert_known_code(code)
    except UnknownErrorCode:
        return None
    return code


# ------------------------------------------------------------------ answers


def _messages(content_type: str, body: bytes) -> list[Any]:
    """The JSON-RPC messages of one answer: one JSON body, or the ``data`` of each event of an
    event stream (at most ``MAX_EVENTS``). ``_Failure`` when it is neither."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise _Failure("tool.output_invalid", _NOT_MCP) from None
    kind = content_type.split(";", 1)[0].strip().lower()
    payloads: list[str] = []
    if kind == "text/event-stream":
        data: list[str] = []
        for line in [*text.splitlines(), ""]:
            if line == "":
                if data:
                    payloads.append("\n".join(data))
                    data = []
                    if len(payloads) > MAX_EVENTS:
                        raise _Failure("tool.output_invalid", _NOT_MCP)
            elif line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))
    elif kind == "application/json":
        payloads.append(text)
    else:
        raise _Failure("tool.output_invalid", _NOT_MCP)
    found: list[Any] = []
    for payload in payloads:
        try:
            message = json.loads(payload)
        except (ValueError, RecursionError):
            raise _Failure("tool.output_invalid", _NOT_MCP) from None
        found.extend(message if isinstance(message, list) else [message])
    return found


def _response(messages: Sequence[Any], request_id: int) -> dict[str, Any]:
    """The JSON-RPC response to ``request_id``; a server's own requests and notifications in the
    same answer are skipped, never acted on."""
    for message in messages:
        if (
            isinstance(message, dict)
            and message.get("jsonrpc") == "2.0"
            and type(message.get("id")) is int
            and message["id"] == request_id
            and ("result" in message or "error" in message)
        ):
            return message
    raise _Failure("tool.output_invalid", _NOT_MCP)


def _clean(value: Any, depth: int = 0) -> bool:
    """Every string storable as text (no NUL, no lone surrogate), the nesting bounded."""
    if depth > MAX_DEPTH:
        return False
    if isinstance(value, str):
        if "\x00" in value:
            return False
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, dict):
        return all(_clean(k, depth + 1) and _clean(v, depth + 1) for k, v in value.items())
    if isinstance(value, list):
        return all(_clean(v, depth + 1) for v in value)
    return True


def _shaped(result: Mapping[str, Any]) -> dict[str, Any]:
    """The tool's output: ``structuredContent`` when given (an object), else the content list with
    text items kept and every other item reduced to ``{"type": ...}`` (its data, URI and
    annotations dropped)."""
    if "structuredContent" in result:
        structured = result["structuredContent"]
        if not isinstance(structured, dict):
            raise _Failure("tool.output_invalid", _NOT_MCP)
        return structured
    content = result.get("content", [])
    if not isinstance(content, list) or len(content) > MAX_CONTENT_ITEMS:
        raise _Failure("tool.output_invalid", _NOT_MCP)
    items: list[dict[str, Any]] = []
    for item in content:
        if not isinstance(item, dict):
            raise _Failure("tool.output_invalid", _NOT_MCP)
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            items.append({"type": "text", "text": item["text"]})
        elif isinstance(kind, str) and kind in _CONTENT_TYPES and kind != "text":
            items.append({"type": kind})
        else:
            raise _Failure("tool.output_invalid", _NOT_MCP)
    return {"content": items}


# ------------------------------------------------------------------ the executor


class McpToolExecutor:
    """Runs the pinned imported MCP tools of one run (see the module docstring).

    ``tools`` are the pinned descriptors, each ``source == "mcp"``; ``routes`` maps the run's
    route names to their base URLs (``routes_from_spec``); ``broker_token`` is the run's broker
    token, the only credential sent. ``transport`` is for tests. A descriptor that is not an
    imported MCP tool, or whose schemas this executor would not validate with, refuses the whole
    set with ``tool.manifest_mismatch`` (fail closed at box start, never at the first call).
    """

    def __init__(
        self,
        tools: Sequence[ToolDescriptor],
        *,
        routes: Mapping[str, str],
        broker_token: SecretStr | None,
        timeout_s: float = CALL_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._tools: dict[tuple[str, int], ToolDescriptor] = {}
        self._input: dict[tuple[str, int], Draft202012Validator] = {}
        self._output: dict[tuple[str, int], Draft202012Validator] = {}
        for tool in tools:
            if not self._admissible(tool):
                raise ApiError(
                    "tool.manifest_mismatch", status=ERROR_CODES["tool.manifest_mismatch"]
                )
            key = (tool.tool_id, tool.schema_version)
            known = self._tools.get(key)
            if known is not None and known != tool:
                # Two descriptions of one pinned version: which one binds is not decidable.
                raise ApiError(
                    "tool.manifest_mismatch", status=ERROR_CODES["tool.manifest_mismatch"]
                )
            self._tools[key] = tool
            self._input[key] = pinned_validator(tool.input_schema)
            self._output[key] = pinned_validator(tool.output_schema)
        self._routes = dict(routes)
        self._broker_token = broker_token
        self._timeout_s = timeout_s
        self._transport = transport

    @staticmethod
    def _admissible(tool: ToolDescriptor) -> bool:
        if tool.source != "mcp" or tool.reconcile_operation is not None:
            return False
        if _SERVER_TOOL.fullmatch(tool.tool_id) is None or not _MCP_NAME.fullmatch(tool.name):
            return False
        return _schema_ok(tool.input_schema) and _schema_ok(tool.output_schema)

    @property
    def descriptors(self) -> tuple[ToolDescriptor, ...]:
        return tuple(self._tools.values())

    def knows(self, tool_id: str) -> bool:
        """Whether any pinned version of ``tool_id`` is an imported MCP tool here."""
        return any(t == tool_id for t, _ in self._tools)

    async def execute(self, call: ToolCall) -> ToolResult:
        key = (call.tool_id, call.schema_version)
        tool = self._tools.get(key)
        if tool is None:
            code = "tool.version_not_found" if self.knows(call.tool_id) else "tool.not_found"
            return ToolResult(error=ToolError(code=code), untrusted=False)
        started = time.monotonic()
        try:
            output = await self._call(tool, key, call)
        except _Failure as failure:
            error = ToolError(code=failure.code, message=failure.message)
            return ToolResult(error=error, untrusted=True, duration_ms=_ms(started))
        except _Unknown:
            raise TimeoutError("the MCP tool call did not finish; its outcome is unknown") from None
        return ToolResult(output=output, untrusted=True, duration_ms=_ms(started))

    async def _call(
        self, tool: ToolDescriptor, key: tuple[str, int], call: ToolCall
    ) -> dict[str, Any]:
        refused = _schema_failure(self._input[key], call.input, "tool.input_invalid")
        if refused is not None:
            raise refused
        route = server_route(tool.tool_id)
        base = self._routes.get(route)
        if base is None or _route_name(base) != route:
            raise _Failure(
                "broker.destination_not_bound", "this MCP server is not bound to the run"
            )
        if self._broker_token is None:
            raise _Failure("broker.token_invalid", "the run has no broker token")
        params: dict[str, Any] = {"name": tool.name, "arguments": call.input}
        if tool.accepts_idempotency_key and call.idempotency_key is not None:
            params["_meta"] = {IDEMPOTENCY_META_KEY: call.idempotency_key}
        session = _Session(
            base, self._broker_token, self._transport, write=tool.effect == "write_act"
        )
        try:
            with _quiet_http_logs():
                result = await asyncio.wait_for(session.run(params), self._timeout_s)
        except TimeoutError:
            if session.call_sent:
                raise _Unknown() from None
            raise _Failure("mcp_server.unreachable", _UNREACHABLE) from None
        output = _shaped(result)
        if not _clean(output):
            raise _Failure("tool.output_invalid", _NOT_MCP)
        refused = _schema_failure(self._output[key], output, "tool.output_invalid")
        if refused is not None:
            raise refused
        if len(json.dumps(output, separators=(",", ":"))) > MAX_OUTPUT_BYTES:
            raise _Failure("tool.output_invalid", "the output is larger than the box keeps")
        return output


def _refuse_cookies(client: httpx.AsyncClient) -> None:
    """Give the client's jar a policy that admits no domain: a server's ``Set-Cookie`` is never
    stored, so it is never sent back (server output stays out of the requests that follow). Set
    on the client's own jar, because the client copies a jar it is given into one with the
    default policy."""
    client.cookies.jar.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))


class _Session:
    """One call's three requests to one base URL. Holds the broker token only while it runs."""

    def __init__(
        self,
        base: str,
        token: SecretStr,
        transport: httpx.AsyncBaseTransport | None,
        *,
        write: bool,
    ) -> None:
        self._base = base
        #: A write/act tool: an answer cut short after tools/call is an unknown outcome.
        self._write = write
        self._token = token
        self._transport = transport
        self._session_id: str | None = None
        self._protocol: str | None = None
        self.call_sent = False

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
            "User-Agent": "oaf-box-mcp",
        }
        if self._protocol is not None:
            headers["MCP-Protocol-Version"] = self._protocol
        if self._session_id is not None:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def run(self, params: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(
            transport=self._transport,
            trust_env=False,  # no proxy setting, no netrc
            follow_redirects=False,
            timeout=httpx.Timeout(CALL_TIMEOUT_S),
        ) as client:
            _refuse_cookies(client)
            init = await self._post(
                client,
                {
                    "jsonrpc": "2.0",
                    "id": _INITIALIZE_ID,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "oaf-box", "version": _client_version()},
                    },
                },
                expect=_INITIALIZE_ID,
            )
            if "result" not in init or not isinstance(init["result"], dict):
                raise _Failure("mcp_server.unreachable", _UNREACHABLE)
            answered = init["result"].get("protocolVersion")
            if not isinstance(answered, str):
                raise _Failure("mcp_server.unreachable", _UNREACHABLE)  # no hashing a list
            self._protocol = answered if answered in KNOWN_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            await self._post(
                client, {"jsonrpc": "2.0", "method": "notifications/initialized"}, expect=None
            )
            answer = await self._post(
                client,
                {"jsonrpc": "2.0", "id": _CALL_ID, "method": "tools/call", "params": params},
                expect=_CALL_ID,
                is_call=True,
            )
        if "error" in answer:
            raise _Failure("platform.unavailable", _CALL_FAILED)
        result = answer.get("result")
        if not isinstance(result, dict):
            raise self._unread()
        if result.get("isError") is True:
            raise _Failure("platform.unavailable", _CALL_FAILED)
        return result

    async def _post(
        self,
        client: httpx.AsyncClient,
        message: dict[str, Any],
        *,
        expect: int | None,
        is_call: bool = False,
    ) -> dict[str, Any]:
        body = json.dumps(message, separators=(",", ":")).encode()
        if is_call:
            self.call_sent = True
        try:
            async with client.stream(
                "POST", self._base, content=body, headers=self._headers()
            ) as response:
                status = response.status_code
                content_type = response.headers.get("content-type", "")
                session_id = response.headers.get("mcp-session-id")
                raw = bytearray()
                async for chunk in response.aiter_raw():
                    raw += chunk
                    if len(raw) > MAX_RESPONSE_BYTES:
                        if is_call:
                            raise self._unread()
                        raise _Failure(
                            "tool.output_invalid", "the answer is larger than the box reads"
                        )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol):
            # Nothing reached the server: a definite failure even for tools/call.
            raise _Failure("mcp_server.unreachable", _UNREACHABLE) from None
        except httpx.HTTPError:
            if is_call:
                raise _Unknown() from None
            raise _Failure("mcp_server.unreachable", _UNREACHABLE) from None
        data = bytes(raw)
        if status < 200 or status >= 300:
            broker = _broker_code(status, data)
            if broker is not None:
                raise _Failure(broker, f"the broker refused the request (HTTP {status})")
            if is_call and self._write:
                # Not a broker refusal and not a JSON-RPC answer: nothing parsed says the
                # write did not happen.
                raise _Unknown()
            if is_call:
                raise _Failure("platform.unavailable", f"{_CALL_FAILED} (HTTP {status})")
            raise _Failure("mcp_server.unreachable", f"{_UNREACHABLE} (HTTP {status})")
        if expect == _INITIALIZE_ID and session_id is not None:
            if _SESSION_ID.fullmatch(session_id) is None:
                raise _Failure("mcp_server.unreachable", _UNREACHABLE)
            self._session_id = session_id
        if expect is None:
            return {}
        try:
            return _response(_messages(content_type, data), expect)
        except _Failure:
            if is_call:
                raise self._unread() from None
            raise _Failure("mcp_server.unreachable", _UNREACHABLE) from None

    def _unread(self) -> Exception:
        """What a ``tools/call`` answer that was not read whole or did not parse becomes: for a
        write/act tool an unknown outcome (the write was delivered and nothing parsed says it
        failed, so it must never be retried as failed); for a read tool ``tool.output_invalid``."""
        if self._write:
            return _Unknown()
        return _Failure("tool.output_invalid", _NOT_MCP)


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
