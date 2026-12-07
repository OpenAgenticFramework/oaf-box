# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``OpenApiToolExecutor``: one imported OpenAPI operation, sent on its own broker route only.

M05 B5 (OpenAgenticFramework#598). An imported tool's descriptor carries its ``http_call`` (the
method, the path template, the server host, the declared parameters and whether it takes a JSON
body). The executor is built with the run's **pinned** descriptors and nothing else: what the
import looks like now changes nothing a pinned version sends.

**One call**, in this order:

1. validate the input against the pinned ``input_schema`` (``tool.input_invalid``), through a
   registry that fetches nothing;
2. build the request from the input's ``path``, ``query``, ``header`` and ``body`` groups, each
   key one the ``http_call`` declares in that place (``tool.input_invalid`` otherwise):

   * a **path value** is one segment. ``.``, ``..``, an empty value or one containing ``..`` is
     refused on every route. On an **import route** it must also be 1 to 255 characters of
     ``A-Z a-z 0-9 - _ . @``, sent raw, because that is all the broker's ``{id}`` placeholder
     admits (M10 section 3), so anything else is refused here before it is sent. On a
     **credential-free route** it is percent-encoded as exactly one segment (a ``/`` is ``%2F``);
   * a **query value** is a string, number or boolean, or a list of them (repeated keys);
   * a **header** is a declared one, never a credential (``Authorization``, ``X-API-Key``, any
     name with a credential word such as ``key``, ``token`` or ``secret``), cookie, host or
     transport header, and its value is one ASCII line;
   * a **body** only when the operation takes JSON, at most ``MAX_REQUEST_BODY_BYTES``;

3. take the route: for a tool with a connection kind, the one run route named
   ``<connection id>.<opi id>`` (``broker.destination_not_bound`` when there is none or more than
   one); for a tool with none, ``free.<server_host>``. The base URL must name that route;
4. send it with the **broker token** as the only credential, following no redirect, reading no
   proxy setting and storing no cookie;
5. return ``{"status", "body", "truncated"}``: ``body`` is the parsed JSON when the answer is
   JSON, read whole and parses, else the text; at most ``MAX_BODY_BYTES`` is read, and
   ``truncated`` says the answer was longer.

**Any status the service answers is a result**, as for ``http.*``, so the output is not held to
the pinned output schema (which describes the success body only). Only a broker refusal or no
answer is a ``ToolResult.error``. Every result, success or error, is ``untrusted``. Error messages
are fixed text and never carry anything the service wrote.

**An unknown outcome raises.** A write (any effect but ``read``, an unknown one included) whose
request may have reached the service and that got no complete answer (a timeout, a dropped
connection) raises ``TimeoutError``: only the caller, through M9's ledger, can say what happens
next, and an imported tool has no reconcile check (oaf-api: ``tool.no_reconcile``). A read
operation's missing answer is ``broker.upstream_unreachable``.

This module logs nothing, and holds the HTTP client's loggers at WARNING while a call runs, as the
MCP client does (a response header is the service's choice).
"""

import asyncio
import json
import re
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
from jsonschema import Draft202012Validator
from oaf_kernel.contracts.m05_tools import (
    ERROR_CODES,
    HttpCall,
    ToolCall,
    ToolDescriptor,
    ToolError,
    ToolResult,
)
from oaf_kernel.errors import ApiError
from pydantic import SecretStr

from oaf_box.mcp_client.executor import (
    _broker_code,
    _clean,
    _quiet_http_logs,
    _refuse_cookies,
    _route_name,
    _schema_failure,
    _schema_ok,
    pinned_validator,
)

__all__ = [
    "CALL_TIMEOUT_S",
    "MAX_BODY_BYTES",
    "MAX_REQUEST_BODY_BYTES",
    "OpenApiToolExecutor",
    "import_id_of",
]

#: One call may take this long, end to end (M05 B5).
CALL_TIMEOUT_S = 60.0
#: The most of an answer's body read and returned (M05 B5); ``truncated`` past it.
MAX_BODY_BYTES = 1024 * 1024
#: The largest JSON body sent.
MAX_REQUEST_BODY_BYTES = 1024 * 1024
#: The longest header value sent (``http.*``'s bound).
MAX_HEADER_BYTES = 8 * 1024
#: The longest path value sent on a credential-free route, before encoding.
MAX_FREE_SEGMENT_CHARS = 1024

#: An imported tool id: ``<opi id>.<segment>`` (the kernel's ``imported_tool_id``).
_IMPORTED_TOOL = re.compile(r"(opi_[0-9a-f]{32})\.[a-z][a-z0-9_]{0,63}")
#: A connection route of an import: ``<connection id>.<opi id>``.
_CONNECTION_ID = r"[a-z]{2,8}_[0-9a-f]{32}"
#: What M10's ``{id}`` placeholder admits, raw (M10 section 3).
_ID_SEGMENT = re.compile(r"[A-Za-z0-9\-_.@]{1,255}")
_PLACEHOLDER = re.compile(r"\{([^{}/]+)\}")
#: Headers a tool never sets: the credential, cookies and the transport are the platform's.
_RESERVED_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "te",
        "upgrade",
        "accept-encoding",
    }
)
#: Credential headers by name. A credential only ever comes from the broker: the connection kind's
#: header is injected there, and an operation's ``apiKey``-in-header scheme names one of these or a
#: name ``_CREDENTIAL_WORD`` catches. The descriptor does not carry the document's
#: ``securitySchemes``, so the box refuses by name whatever the import declared.
_CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-api-token",
        "api-key",
        "apikey",
        "x-apikey",
        "x-auth-token",
        "x-access-token",
        "x-amz-security-token",
        "x-goog-api-key",
        "ocp-apim-subscription-key",
        "private-token",
        "x-csrf-token",
        "x-xsrf-token",
    }
)
#: A header whose name holds one of these words as a ``-``/``_``-separated part is a credential
#: header too (``X-Client-Secret``, ``X-Session-Id``, ``Stripe-Signature``, ``X-Auth``).
_CREDENTIAL_WORD = re.compile(
    r"(?:^|[-_])(?:auth|authorization|authentication|token|key|apikey|secret|password|passwd"
    r"|session|cookie|credential|credentials|signature|bearer|jwt)(?:$|[-_])"
)
#: Named exceptions to ``_CREDENTIAL_WORD``: they carry no credential.
_NOT_CREDENTIAL = frozenset({"idempotency-key"})


def _credential_header(name: str) -> bool:
    """Whether a header is one a caller may never set (see ``_CREDENTIAL_HEADERS``)."""
    lowered = name.lower()
    if lowered in _CREDENTIAL_HEADERS:
        return True
    return lowered not in _NOT_CREDENTIAL and _CREDENTIAL_WORD.search(lowered) is not None


_GROUPS = frozenset({"path", "query", "header", "body"})
#: A credential-free route is ``free.<host>`` (``oaf_box.library.routes``; not imported, since the
#: library imports this module).
_FREE_ROUTE_PREFIX = "free."

_UNREACHABLE = "the service could not be reached through its route"


class _Failure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


class _Unknown(Exception):
    """The write may have reached the service and no complete answer came back."""


def import_id_of(tool_id: str) -> str:
    """The ``opi_…`` id an imported tool belongs to. ``ValueError`` for any other id."""
    match = _IMPORTED_TOOL.fullmatch(tool_id)
    if match is None:
        raise ValueError("an imported OpenAPI tool's id is <opi id>.<segment>")
    return match.group(1)


def _invalid(message: str) -> _Failure:
    return _Failure("tool.input_invalid", message)


def _scalar(value: Any) -> str:
    """A query or header value as text: a string, a number or a boolean, nothing else."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return json.dumps(value)
    raise _invalid("a query or header value is a string, a number or a boolean")


def _group(given: Mapping[str, Any], name: str) -> dict[str, Any]:
    value = given.get(name, {})
    if not isinstance(value, dict):
        raise _invalid(f"the {name} group is an object")
    return value


def _segment(name: str, value: Any, *, import_route: bool) -> str:
    """One path value as one encoded segment (see the module docstring)."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise _invalid(f"the path value {name!r} is a string")
    text = str(value)
    if text in ("", ".", "..") or ".." in text:
        raise _invalid(f"the path value {name!r} is not one plain path segment")
    if import_route:
        if _ID_SEGMENT.fullmatch(text) is None:
            raise _invalid(
                f"the path value {name!r} may hold only letters, digits and - _ . @ "
                "(at most 255 characters)"
            )
        return text
    if len(text) > MAX_FREE_SEGMENT_CHARS:
        raise _invalid(f"the path value {name!r} is too long")
    return urllib.parse.quote(text, safe="")


def build_request(
    spec: HttpCall, given: Mapping[str, Any], *, import_route: bool
) -> tuple[str, dict[str, str], bytes | None]:
    """``(path_and_query, headers, body)`` for one call, every value checked as the module
    docstring says. ``_Failure`` (``tool.input_invalid``) for anything else."""
    unknown = set(given) - _GROUPS
    if unknown:
        raise _invalid("the input has a group the operation does not take")
    declared: dict[str, dict[str, bool]] = {"path": {}, "query": {}, "header": {}}
    for parameter in spec.parameters:
        declared[parameter.where][parameter.name] = parameter.required
    groups = {where: _group(given, where) for where in declared}
    for where, values in groups.items():
        if set(values) - set(declared[where]):
            raise _invalid(f"the {where} group has a key the operation does not declare")
        missing = [n for n, required in declared[where].items() if required and n not in values]
        if missing:
            raise _invalid(f"the {where} group is missing a required value")

    path_values = groups["path"]

    def place(match: re.Match[str]) -> str:
        name = match.group(1)
        return _segment(name, path_values[name], import_route=import_route)

    path = _PLACEHOLDER.sub(place, spec.path)

    pairs: list[tuple[str, str]] = []
    for name, value in groups["query"].items():
        if value is None:
            continue
        for item in value if isinstance(value, list) else [value]:
            pairs.append((name, _scalar(item)))
    if pairs:
        path += "?" + urllib.parse.urlencode(pairs, quote_via=urllib.parse.quote)

    headers: dict[str, str] = {}
    for name, value in groups["header"].items():
        if value is None:
            continue
        if name.lower() in _RESERVED_HEADERS or _credential_header(name):
            raise _invalid("a credential, cookie, host or transport header is the platform's")
        text = _scalar(value)
        if not text.isascii() or any(c in text for c in "\r\n\x00") or len(text) > MAX_HEADER_BYTES:
            raise _invalid("a header value is one ASCII line of at most 8 KiB")
        headers[name] = text

    body: bytes | None = None
    if "body" in given:
        if spec.body != "json":
            raise _invalid("this operation takes no body")
        try:
            body = json.dumps(given["body"], separators=(",", ":"), ensure_ascii=False).encode()
        except (TypeError, ValueError, RecursionError):
            raise _invalid("the body is not JSON") from None
        if len(body) > MAX_REQUEST_BODY_BYTES:
            raise _invalid("the body is larger than 1 MiB")
        headers["Content-Type"] = "application/json"
    return path, headers, body


def _shaped(status: int, content_type: str, raw: bytes, truncated: bool) -> dict[str, Any]:
    """``{"status", "body", "truncated"}``: JSON when the answer says JSON, is whole and parses,
    else text (undecodable bytes replaced)."""
    kind = content_type.split(";", 1)[0].strip().lower()
    if not truncated and (kind == "application/json" or kind.endswith("+json")):
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            pass
        else:
            if _clean(parsed):
                return {"status": status, "body": parsed, "truncated": False}
    text = raw.decode("utf-8", "replace").replace("\x00", "\ufffd")
    return {"status": status, "body": text, "truncated": truncated}


class OpenApiToolExecutor:
    """Runs the pinned imported OpenAPI tools of one run (see the module docstring).

    ``tools`` are the pinned descriptors, each ``source == "openapi"`` with an ``http_call``;
    ``routes`` maps the run's route names to their base URLs (``routes_from_spec``);
    ``broker_token`` is the only credential sent. ``transport`` is for tests. A descriptor that is
    not an imported OpenAPI tool, or whose schemas this executor would not validate with, refuses
    the whole set with ``tool.manifest_mismatch`` (fail closed at box start).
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
        for tool in tools:
            key = (tool.tool_id, tool.schema_version)
            known = self._tools.get(key)
            if not self._admissible(tool) or (known is not None and known != tool):
                raise ApiError(
                    "tool.manifest_mismatch", status=ERROR_CODES["tool.manifest_mismatch"]
                )
            self._tools[key] = tool
            self._input[key] = pinned_validator(tool.input_schema)
        self._routes = dict(routes)
        self._broker_token = broker_token
        self._timeout_s = min(timeout_s, CALL_TIMEOUT_S)
        self._transport = transport

    @staticmethod
    def _admissible(tool: ToolDescriptor) -> bool:
        if tool.source != "openapi" or tool.http_call is None:
            return False
        if tool.reconcile_operation is not None or tool.accepts_idempotency_key:
            return False
        if _IMPORTED_TOOL.fullmatch(tool.tool_id) is None:
            return False
        return _schema_ok(tool.input_schema) and _schema_ok(tool.output_schema)

    @property
    def descriptors(self) -> tuple[ToolDescriptor, ...]:
        return tuple(self._tools.values())

    def knows(self, tool_id: str) -> bool:
        """Whether any pinned version of ``tool_id`` is an imported OpenAPI tool here."""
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
            raise TimeoutError("the API call did not finish; its outcome is unknown") from None
        return ToolResult(output=output, untrusted=True, duration_ms=_ms(started))

    def _route(self, tool: ToolDescriptor) -> tuple[str, bool]:
        """``(base URL, is an import route)`` for the tool, or ``broker.destination_not_bound``."""
        spec = tool.http_call
        assert spec is not None  # _admissible
        if tool.connection_kind is not None:
            pattern = re.compile(rf"{_CONNECTION_ID}\.{re.escape(import_id_of(tool.tool_id))}")
            names = [n for n in self._routes if pattern.fullmatch(n)]
            if len(names) == 1 and _route_name(self._routes[names[0]]) == names[0]:
                return self._routes[names[0]], True
            raise _Failure(
                "broker.destination_not_bound", "this API's connection is not bound to the run"
            )
        name = _FREE_ROUTE_PREFIX + spec.server_host  # HttpCall holds it to a lowercase DNS name
        base = self._routes.get(name)
        if base is None or _route_name(base) != name:
            raise _Failure(
                "broker.destination_not_bound", "this API's host is not one the agent may reach"
            )
        return base, False

    async def _call(
        self, tool: ToolDescriptor, key: tuple[str, int], call: ToolCall
    ) -> dict[str, Any]:
        refused = _schema_failure(self._input[key], call.input, "tool.input_invalid")
        if refused is not None:
            raise _Failure(refused.code, refused.message)
        spec = tool.http_call
        assert spec is not None  # _admissible
        base, import_route = self._route(tool)
        path, headers, body = build_request(spec, call.input, import_route=import_route)
        if self._broker_token is None:
            raise _Failure("broker.token_invalid", "the run has no broker token")
        # Anything not pinned as a read is a write: an unknown effect gets an unknown outcome.
        write = tool.effect != "read"
        sent = {"maybe": False}
        try:
            with _quiet_http_logs():
                return await asyncio.wait_for(
                    self._send(spec.method, base + path, headers, body, sent, write=write),
                    self._timeout_s,
                )
        except TimeoutError:
            if write and sent["maybe"]:
                raise _Unknown() from None
            raise _Failure("broker.upstream_unreachable", _UNREACHABLE) from None

    async def _send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        sent: dict[str, bool],
        *,
        write: bool,
    ) -> dict[str, Any]:
        assert self._broker_token is not None
        out = {
            **headers,
            "Authorization": f"Bearer {self._broker_token.get_secret_value()}",
            "Accept": "application/json, */*;q=0.5",
            "Accept-Encoding": "identity",
            "User-Agent": "oaf-box-openapi",
        }
        async with httpx.AsyncClient(
            transport=self._transport,
            trust_env=False,  # no proxy setting, no netrc
            follow_redirects=False,
            timeout=httpx.Timeout(CALL_TIMEOUT_S),
        ) as client:
            _refuse_cookies(client)
            try:
                sent["maybe"] = True
                async with client.stream(method, url, content=body, headers=out) as response:
                    status = response.status_code
                    content_type = response.headers.get("content-type", "")
                    raw = bytearray()
                    truncated = False
                    if method != "HEAD":
                        # Never more kept than one byte past the limit, checked before it is
                        # added: one huge chunk cannot grow ``raw`` beyond it.
                        async for chunk in response.aiter_raw():
                            room = MAX_BODY_BYTES + 1 - len(raw)
                            raw += chunk[:room]
                            if len(raw) > MAX_BODY_BYTES:
                                truncated = True
                                break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol):
                # Nothing reached the broker: a definite failure, a write included.
                sent["maybe"] = False
                raise _Failure("broker.upstream_unreachable", _UNREACHABLE) from None
            except httpx.HTTPError:
                if write:
                    raise _Unknown() from None
                raise _Failure("broker.upstream_unreachable", _UNREACHABLE) from None
        data = bytes(raw[:MAX_BODY_BYTES])
        if status >= 400:
            broker = _broker_code(status, data)
            if broker is not None:
                raise _Failure(broker, f"the broker refused the request (HTTP {status})")
        return _shaped(status, content_type, data, truncated)


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
