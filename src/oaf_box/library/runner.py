# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``BoxToolRunner``: M05's ``ToolRunner`` in the box, for extension packages and built-ins.

``prepare_box`` verifies and installs the run's packages (``oaf_box.library.prepare``).
``execute`` runs one pinned tool version:

1. find the tool: the meta assistant's (``assistant``, ``oaf_box.assistant_tools``, run in this
   process under the run's credential, P3-8a), else a prepared package's, else a pinned imported
   MCP tool's (``mcp_tools``, run by
   ``oaf_box.mcp_client.McpToolExecutor``, P3-2c), else a pinned imported OpenAPI operation's
   (``openapi_tools``, run by ``oaf_box.openapi_client.OpenApiToolExecutor``, M05 B5), else a
   built-in through ``BuiltinToolRunner``
   (until the built-ins ship as the signed ``oaf/builtin`` package, P3-1c); ``tool.not_found`` or
   ``tool.version_not_found`` otherwise;
2. validate the input against the pinned schema (``tool.input_invalid``);
3. run the tool in its package's venv, in a child process given only the tool's own route base
   URLs (``oaf_box.library.routes``), a broker token when it has a route, and
   ``oaf_idempotency_key`` when the tool accepts one (ADR 0002 rule 8). The URLs and the token are
   a ``Lease`` the runner's ``broker_access`` gives for that one call
   (``oaf_box.broker_access``): in an engine box, a per-call token and loopback URLs of the
   harness's ``BrokerProxy``, so the broker token itself is never in a child's environment
   (oaf-engines#133);
4. validate the output (``tool.output_invalid``).

**Nothing is raised for a tool failure**: every failure above, a failure the tool means (an
exception with ``oaf_error_code``), and anything else it raises (``platform.internal``, without the
exception's text) comes back as ``ToolResult.error``. The one exception is a call that does not
finish within ``timeout_s``: its child is killed and ``TimeoutError`` is raised, because the tool
may or may not have taken effect, and only the caller (through M9's ledger) can say what happens
next. A result is ``untrusted`` when the tool has a connection kind or hosts (M05 section 2), and
always for ``UNTRUSTED_RESULT_TOOLS``.

``reconcile`` runs the manifest's named reconcile tool on the same input. Its output is
``{"outcome": "done" | "not_done" | "unknown", "result": {...}}``, ``result`` only when done and
valid against the original tool's output schema; anything else is ``unknown`` (fail closed).

Every secret value the runner hands a tool (the broker token, and any minted credential given
through ``secrets`` or ``remember_secret``) is scrubbed, in plain, base64 and hex form, from every
output, error message and reconcile result before it leaves. A validation error names only the
schema rule that failed, never a key or value. A tool runs in its own session and process group,
and the whole group is killed when the call ends, on time or not.

**Isolation between tools in one box is not provided, and the box is the boundary.** Every tool
runs as the box's one user (M10: UID 10001, no capabilities, ``no_new_privs``), so it cannot be
given a uid of its own, and a tool can read what another tool of the same box can: its
environment through ``/proc``, its venv, its scratch files. Neither M05 nor ADR 0002 asks for more:
all the tools in a box serve one run of one agent, which pinned every one of them at publish, and
everything a tool is handed is the run's anyway. Per-tool isolation is tracked as oaf-box#25
(Phase 3). What a tool is handed, though, is a lease, not the broker token: through the proxy it
reaches only its own routes, and only while its call runs.

**No connection secret is ever handed to a tool** (OpenAgenticFramework#668, the fix for #713).
The email tools (``imap_smtp``) were the one kind whose password entered the box as an injected
file; they now reach the broker's mail routes (``<connection_id>.mail_read`` and ``.mail_send``)
like every other connection tool, with the broker token as their only credential, and the broker
speaks IMAP and SMTP upstream. There is no injected file, no setting naming one, and nothing here
reads ``/run/oaf`` on a tool's behalf.

**``files.save_artifact`` runs in this process** (the platform package's tool only): it uploads a
workspace file with the run's own credential, which never reaches a child process, through the
``artifacts`` store it was given (the box agent's ``BoxClient.save_file``). Without one it answers
``platform.unavailable``.

**``memory.read`` and ``memory.save`` run in this process** for the same reason (#22), through the
``memory`` store (``BoxClient``). What ``memory.read`` answers is always ``untrusted``: it is
usually text of a page or a mail that an earlier run kept, and keeping it does not make it ours.

The library decides no approval and writes no ledger row (M05 section 2); ``Ledger`` is a client
for its callers.
"""

import asyncio
import copy
import json
import os
import signal
import stat
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from oaf_kernel.contracts.m05_tools import (
    BUILTIN_TOOL_IDS,
    ERROR_CODES,
    GITHUB_TOKEN,
    OUTCOME_UNKNOWN,
    PLATFORM_PUBLISHER,
    UNTRUSTED_RESULT_TOOLS,
    PackageMount,
    ReconcileOutcome,
    ToolCall,
    ToolDescriptor,
    ToolError,
    ToolResult,
    TrustRoot,
)
from oaf_kernel.errors import ApiError, UnknownErrorCode, assert_known_code
from oaf_kernel.logmask import MaskingFilter
from pydantic import SecretStr

from oaf_box import schemas
from oaf_box.agent.client import FileTooLarge
from oaf_box.agent.errors import BoxStop, Refused, Unreachable
from oaf_box.assistant_tools.executor import ENTRY_POINTS as ASSISTANT_TOOL_IDS
from oaf_box.assistant_tools.executor import AssistantToolExecutor
from oaf_box.broker_access import BrokerAccess
from oaf_box.ingestion.parsers import Unparseable, parse
from oaf_box.library.masking import BOX_TTL_S
from oaf_box.library.masking import remember as remember_in_logs
from oaf_box.library.prepare import PACKAGES_DIR, BoxPlatform, PreparedPackage, prepare_packages
from oaf_box.library.routes import (
    BROKER_TOKEN_ENV,
    FREE_ROUTE_PREFIX,
    FREE_WILDCARD_ROUTE,
    HOST_WAIT_S,
    route_env_name,
    tool_route_env,
)
from oaf_box.mcp_client.executor import McpToolExecutor
from oaf_box.openapi_client.executor import OpenApiToolExecutor
from oaf_box.tools.errors import ToolFailure
from oaf_box.tools.files import Workspace
from oaf_box.tools.runner import CHECKOUT_PATH, BuiltinToolRunner

__all__ = [
    "CALL_TIMEOUT_S",
    "IDEMPOTENCY_ARGUMENT",
    "MAX_ANSWER_BYTES",
    "MAX_ARTIFACT_BYTES",
    "MAX_READ_TEXT_BYTES",
    "MAX_READ_TEXT_CHARS",
    "MAX_READ_TEXT_PAGES",
    "READ_MEMORY",
    "READ_TEXT",
    "SAVE_ARTIFACT",
    "SAVE_MEMORY",
    "VENV_ROOT",
    "ArtifactStore",
    "BoxToolRunner",
    "MemoryStore",
    "RunFiles",
]

#: Where package venvs are built (or found, when the runner mounts its cache there).
VENV_ROOT = Path("/tmp/oaf/venvs")
#: The reserved argument a tool that accepts an idempotency key receives it as (ADR 0002 rule 8).
IDEMPOTENCY_ARGUMENT = "oaf_idempotency_key"
#: One call may take this long before its outcome is unknown.
CALL_TIMEOUT_S = 300.0
#: The most a tool's answer may be, as JSON.
MAX_ANSWER_BYTES = 8 * 1024 * 1024

#: The platform package's tool that runs in this process (``ArtifactStore``).
SAVE_ARTIFACT = "files.save_artifact"
#: The platform package's tools that use the run's memory, in this process (``MemoryStore``).
READ_MEMORY = "memory.read"
SAVE_MEMORY = "memory.save"
#: The platform package's tool that reads one of the run's files, in this process (``RunFiles``).
READ_TEXT = "files.read_text"
#: The largest run file ``files.read_text`` downloads, the most PDF pages it reads, and the most
#: text it answers (``truncated`` past it; ``web.fetch`` answers the same).
MAX_READ_TEXT_BYTES = 32 * 1024 * 1024
MAX_READ_TEXT_PAGES = 500
MAX_READ_TEXT_CHARS = 200_000
#: How long ``files.read_text`` waits for the parser. A thread cannot be stopped, so past this the
#: call answers and the parse is left to finish on its own.
READ_TEXT_TIMEOUT_S = 120.0
#: The largest workspace file ``files.save_artifact`` uploads.
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
#: The most text ``files.save_artifact@2`` stores from its ``content`` (UTF-8 bytes,
#: OpenAgenticFramework#740). The text is a model-written tool argument, recorded like any input,
#: so it is kept far below the workspace file's cap.
MAX_CONTENT_BYTES = 1024 * 1024
_DEFAULT_CONTENT_TYPE = "application/octet-stream"

_HOST = Path(__file__).with_name("_host.py")
_INTERNAL = "the tool failed inside the box"
_MESSAGE_CHARS = 1000
_OUTCOMES = frozenset({"done", "not_done", "unknown"})


class _Failure(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.message = message


class ArtifactStore(Protocol):
    """Stores bytes as one of the run's files (M18) and answers its ``fil_`` id: the box agent's
    ``BoxClient.save_file``."""

    async def save_file(self, name: str, content_type: str, data: bytes) -> str: ...


class RunFiles(Protocol):
    """Reads one of the run's files (M18) under the run's credential: the box agent's
    ``BoxClient.read_file``. ``FileTooLarge`` past ``max_bytes``."""

    async def read_file(self, file_id: str, max_bytes: int) -> bytes: ...


class MemoryStore(Protocol):
    """What the run's own workflow or agent keeps between runs: the box agent's ``BoxClient``."""

    async def read_memory(self, key: str) -> dict[str, Any]: ...

    async def save_memory(self, key: str, text: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class _PackageTool:
    descriptor: ToolDescriptor
    package: PreparedPackage


class BoxToolRunner:
    """The in-box tool library (M05 ``ToolRunner``).

    ``routes`` maps each of the run's route names to its base URL (``routes_from_spec``);
    ``tool_routes`` maps a tool id to the route names bound to it, the only ones it is given.
    ``builtins`` runs the built-in tools; without it they are ``tool.not_found``. ``mcp_tools``
    are the run's pinned imported MCP tools (``source == "mcp"``), each called through its server's
    route only (``oaf_box.mcp_client``). ``openapi_tools`` are the run's pinned imported OpenAPI
    operations (``source == "openapi"``), each sent on its import's route only
    (``oaf_box.openapi_client``). ``packages_dir``, ``venv_root`` and ``box`` are the mounts,
    the venv directory and the image's platform. ``artifacts`` and ``workspace`` are what
    ``files.save_artifact`` uploads with and from, ``memory`` what the memory tools use, and
    ``files`` what ``files.read_text`` downloads with.
    ``broker_access`` gives each package-tool call
    its lease (``oaf_box.broker_access``); it is required whenever ``broker_token`` is given, so no
    caller gets the broker token into a child by leaving it out.
    """

    def __init__(
        self,
        *,
        builtins: BuiltinToolRunner | None = None,
        routes: Mapping[str, str] | None = None,
        tool_routes: Mapping[str, Sequence[str]] | None = None,
        broker_token: SecretStr | None = None,
        broker_access: BrokerAccess | None = None,
        secrets: Sequence[SecretStr] = (),
        mcp_tools: Sequence[ToolDescriptor] = (),
        openapi_tools: Sequence[ToolDescriptor] = (),
        packages_dir: Path = PACKAGES_DIR,
        venv_root: Path = VENV_ROOT,
        box: BoxPlatform | None = None,
        timeout_s: float = CALL_TIMEOUT_S,
        assistant: AssistantToolExecutor | None = None,
        artifacts: ArtifactStore | None = None,
        workspace: str | Path = CHECKOUT_PATH,
        memory: MemoryStore | None = None,
        files: RunFiles | None = None,
    ) -> None:
        if broker_token is not None and broker_access is None:
            raise ValueError(
                "a runner given the broker token needs a broker_access for its children"
            )
        self._builtins = builtins
        self._broker_access = broker_access
        self._artifacts = artifacts
        self._memory = memory
        self._files = files
        self._workspace = workspace
        self._assistant = assistant
        self._routes = dict(routes or {})
        self._tool_routes = {tool: tuple(names) for tool, names in (tool_routes or {}).items()}
        self._broker_token = broker_token
        self._packages_dir = packages_dir
        self._venv_root = venv_root
        self._box = box or BoxPlatform.current()
        self._timeout_s = timeout_s
        self._tools: dict[tuple[str, int], _PackageTool] = {}
        self._mcp = McpToolExecutor(
            mcp_tools, routes=self._routes, broker_token=broker_token, timeout_s=timeout_s
        )
        self._openapi = OpenApiToolExecutor(
            openapi_tools, routes=self._routes, broker_token=broker_token, timeout_s=timeout_s
        )
        # Every secret value this runner hands a tool, kept as keyed hashes only: scrubbed from
        # every output, error and reconcile result, in plain, base64 and hex form.
        self._mask = MaskingFilter()
        for secret in (broker_token, *secrets):
            if secret is not None:
                self.remember_secret(secret)

    def with_routes(self, routes: Mapping[str, str]) -> "BoxToolRunner":
        """The same prepared tools, given ``routes`` (name to base URL) and nothing else (one
        workflow step, oaf-box#96): no route, tool binding, imported tool or
        assistant tool of this runner carries over, and preparing a package on one leaves the
        other as it was. Every prepared tool is offered every route, the reconcile checkers
        included, and ``_declared`` still decides which of them a tool may take. The masking is
        shared, so a secret remembered by either is scrubbed by both."""
        given = copy.copy(self)
        given._tools = dict(self._tools)
        given._routes = dict(routes)
        names = tuple(given._routes)
        given._tool_routes = {tool_id: names for tool_id, _ in given._tools}
        given._mcp = McpToolExecutor(
            (), routes={}, broker_token=self._broker_token, timeout_s=self._timeout_s
        )
        given._openapi = OpenApiToolExecutor(
            (), routes={}, broker_token=self._broker_token, timeout_s=self._timeout_s
        )
        given._assistant = None
        return given

    def remember_secret(self, secret: SecretStr) -> None:
        """Scrub ``secret`` (a minted credential read during the run, say) from every later
        result, and mask it in the box's logs (``masking.remember``)."""
        value = secret.get_secret_value()
        self._mask.remember(value, ttl_s=BOX_TTL_S)
        remember_in_logs(value, ttl_s=BOX_TTL_S)

    @property
    def descriptors(self) -> tuple[ToolDescriptor, ...]:
        """Every tool this runner can run: the prepared packages', the pinned MCP tools' and the
        built-ins'."""
        builtins = self._builtins.descriptors if self._builtins is not None else ()
        assistant = self._assistant.descriptors if self._assistant is not None else ()
        shadowed = {key for key in self._tools}
        kept = tuple(
            d
            for d in (*builtins, *self._mcp.descriptors, *self._openapi.descriptors)
            if (d.tool_id, d.schema_version) not in shadowed
        )
        return assistant + kept + tuple(t.descriptor for t in self._tools.values())

    # ------------------------------------------------------------------ prepare_box

    async def prepare_box(self, mounts: list[PackageMount], trust: TrustRoot) -> None:
        """Verify, install and check every mount (``oaf_box.library.prepare``). Any refusal
        raises its ``ApiError`` and registers none of these mounts' tools."""
        with tempfile.TemporaryDirectory(prefix="oaf-prepare-") as work:
            prepared = await asyncio.to_thread(
                prepare_packages,
                mounts,
                trust,
                packages_dir=self._packages_dir,
                venv_root=self._venv_root,
                work=Path(work),
                uv=_uv_bin(),
                box=self._box,
            )
        added: dict[tuple[str, int], _PackageTool] = {}
        for package in prepared:
            for descriptor in package.descriptors:
                key = (descriptor.tool_id, descriptor.schema_version)
                known = self._tools.get(key) or added.get(key)
                if known is not None and known.package.identity != package.identity:
                    # Two packages for one tool version: which code would run is not decidable.
                    raise ApiError("package.version_conflict", status=409)
                if (
                    descriptor.tool_id in BUILTIN_TOOL_IDS
                    and package.manifest.publisher != PLATFORM_PUBLISHER
                ):
                    raise ApiError("tool.manifest_mismatch", status=500)
                if descriptor.tool_id in ASSISTANT_TOOL_IDS:
                    # The assistant's tools run only in this process, under the run's
                    # credential: never as package code in a child, whoever signed it.
                    raise ApiError("tool.manifest_mismatch", status=500)
                added[key] = _PackageTool(descriptor, package)
        self._tools.update(added)

    # ------------------------------------------------------------------ execute

    async def execute(self, call: ToolCall) -> ToolResult:
        if self._assistant is not None and self._assistant.knows(call.tool_id):
            return self._scrubbed(await self._assistant.execute(call))
        package_tool = self._tools.get((call.tool_id, call.schema_version))
        if package_tool is None and self._mcp.knows(call.tool_id):
            return self._scrubbed(await self._mcp.execute(call))
        if package_tool is None and self._openapi.knows(call.tool_id):
            return self._scrubbed(await self._openapi.execute(call))
        if package_tool is None:
            return self._scrubbed(await self._execute_builtin(call))
        if call.tool_id == SAVE_ARTIFACT and _platform_package(package_tool.descriptor):
            return self._scrubbed(await self._save_artifact(package_tool, call))
        if call.tool_id in (READ_MEMORY, SAVE_MEMORY) and _platform_package(
            package_tool.descriptor
        ):
            return self._scrubbed(await self._use_memory(package_tool, call))
        if call.tool_id == READ_TEXT and _platform_package(package_tool.descriptor):
            return self._scrubbed(await self._read_text(package_tool, call))
        started = time.monotonic()
        untrusted = self._untrusted(package_tool)
        try:
            output = await self._run_checked(package_tool, call.input, call.idempotency_key)
        except _Failure as failure:
            # A tool may say itself that it cannot tell (OpenAgenticFramework#629): the code and
            # the field are one fact, and a read tool has no effect to be unsure of.
            unknown = failure.code == OUTCOME_UNKNOWN
            if unknown and package_tool.descriptor.effect == "read":
                failure, unknown = _Failure("platform.internal", _INTERNAL), False
            return self._scrubbed(
                ToolResult(
                    error=ToolError(code=failure.code, message=failure.message),
                    outcome_unknown=unknown,
                    untrusted=untrusted,
                    duration_ms=_ms(started),
                )
            )
        return self._scrubbed(
            ToolResult(output=output, untrusted=untrusted, duration_ms=_ms(started))
        )

    def _untrusted(self, tool: _PackageTool) -> bool:
        """Untrusted when the descriptor says the tool reaches outside (a connection kind or
        hosts) **or** the run actually gave it a route: what it was handed decides too."""
        return _untrusted(tool.descriptor) or bool(self._route_env(tool))

    def _route_env(self, tool: _PackageTool) -> dict[str, str]:
        """The routes a tool is given: bound to it in ``tool_routes`` **and** declared by its
        descriptor. A tool with neither a connection kind nor hosts gets none, whatever is bound;
        a tool of a connection kind the kernel ships gets only that kind's route templates
        (``<connection_id>.<template>``). Any other binding is ignored."""
        return tool_route_env(_declared(tool.descriptor, self._tool_routes), self._routes)

    async def _save_artifact(self, tool: _PackageTool, call: ToolCall) -> ToolResult:
        """``files.save_artifact`` in this process: a regular file of the workspace (the same
        confinement as ``files.read``), at most ``MAX_ARTIFACT_BYTES``, or from schema version 2
        the text given as ``content`` (``_artifact_from_content``), uploaded through the
        ``artifacts`` store. A stop answer is raised (repo rule 10); every other failure is a
        result."""
        started = time.monotonic()
        try:
            _check(tool.descriptor.input_schema, call.input, "tool.input_invalid")
            name, content_type, content = _artifact_from_content(call.input)
            if self._artifacts is None:
                raise _Failure("platform.unavailable", "this box cannot store run files")
            if content is not None:
                data = content
            else:
                path = str(call.input["path"])
                data = await asyncio.to_thread(_read_workspace_file, self._workspace, path)
                name = name or PurePosixPath(path).name
                content_type = content_type or _DEFAULT_CONTENT_TYPE
            try:
                file_id = await self._artifacts.save_file(name, content_type, data)
            except BoxStop:
                raise
            except Refused as refused:
                raise _Failure(refused.code, "the platform refused to store the file") from None
            except Unreachable:
                raise _Failure("platform.unavailable", "the file could not be stored") from None
            output: dict[str, Any] = {
                "file_id": file_id,
                "name": name,
                "content_type": content_type,
                "size": len(data),
            }
            _check(tool.descriptor.output_schema, output, "tool.output_invalid")
        except _Failure as failure:
            # A refusal is a known outcome, so never that code, which the kernel refuses alone.
            refused_as = "platform.internal" if failure.code == OUTCOME_UNKNOWN else failure.code
            error = ToolError(code=refused_as, message=failure.message)
            return ToolResult(error=error, untrusted=False, duration_ms=_ms(started))
        return ToolResult(output=output, untrusted=False, duration_ms=_ms(started))

    async def _read_text(self, tool: _PackageTool, call: ToolCall) -> ToolResult:
        """``files.read_text`` in this process: one of the run's files, downloaded through the
        ``files`` store (at most ``MAX_READ_TEXT_BYTES``) and parsed here, in the box, by the same
        parser knowledge sources use. A PDF over ``MAX_READ_TEXT_PAGES`` pages is refused before
        a page is read; a PDF with no text at all is an answer (every page named), not a failure,
        so the agent can say the document is scanned. A stop answer is raised (repo rule 10);
        every other failure is a result, and the answer is always untrusted."""
        started = time.monotonic()
        try:
            _check(tool.descriptor.input_schema, call.input, "tool.input_invalid")
            if self._files is None:
                raise _Failure("platform.unavailable", "this box cannot read run files")
            file_id = str(call.input["file_id"])
            try:
                data = await self._files.read_file(file_id, MAX_READ_TEXT_BYTES)
            except BoxStop:
                raise
            except FileTooLarge:
                raise _Failure(
                    "tool.file_too_large",
                    f"files.read_text reads files of at most {MAX_READ_TEXT_BYTES} bytes",
                ) from None
            except Refused as refused:
                raise _Failure(refused.code, "the platform refused to give the file") from None
            except Unreachable:
                raise _Failure("platform.unavailable", "the file could not be read") from None
            try:
                parsed = await asyncio.wait_for(
                    asyncio.to_thread(parse, data, max_pages=MAX_READ_TEXT_PAGES, allow_empty=True),
                    READ_TEXT_TIMEOUT_S,
                )
            except TimeoutError:
                raise _Failure(
                    "tool.file_too_large", "the file took too long to read as text"
                ) from None
            except Unparseable as unparseable:
                if unparseable.reason == "too_many_pages":
                    raise _Failure(
                        "tool.file_too_large",
                        f"files.read_text reads PDFs of at most {MAX_READ_TEXT_PAGES} pages",
                    ) from None
                if unparseable.reason == "source_too_large":
                    raise _Failure(
                        "tool.file_too_large", "the file holds more text than can be read"
                    ) from None
                # A short machine reason, never anything the document said.
                raise _Failure(
                    "tool.input_invalid",
                    f"the file could not be read as text ({unparseable.reason})",
                ) from None
            except Exception:
                # A hostile file can make a reader fail in a way it does not name (a zlib or
                # struct error deep in pypdf): still a result, with fixed text.
                raise _Failure("tool.input_invalid", "the file could not be read as text") from None
            truncated = len(parsed.text) > MAX_READ_TEXT_CHARS
            output = {
                "text": parsed.text[:MAX_READ_TEXT_CHARS],
                "format": parsed.format,
                "pages_without_text": list(parsed.pages_without_text),
                "truncated": truncated,
            }
            _check(tool.descriptor.output_schema, output, "tool.output_invalid")
        except _Failure as failure:
            refused_as = "platform.internal" if failure.code == OUTCOME_UNKNOWN else failure.code
            error = ToolError(code=refused_as, message=failure.message)
            return ToolResult(error=error, untrusted=True, duration_ms=_ms(started))
        return ToolResult(output=output, untrusted=True, duration_ms=_ms(started))

    async def _use_memory(self, tool: _PackageTool, call: ToolCall) -> ToolResult:
        """``memory.read`` and ``memory.save`` in this process. A stop answer is raised (repo rule
        10); every other failure is a result."""
        started = time.monotonic()
        reads = call.tool_id == READ_MEMORY
        try:
            _check(tool.descriptor.input_schema, call.input, "tool.input_invalid")
            if self._memory is None:
                raise _Failure("platform.unavailable", "this box cannot reach the run's memory")
            key = str(call.input["key"])
            try:
                if reads:
                    output = await self._memory.read_memory(key)
                else:
                    output = await self._memory.save_memory(key, str(call.input["text"]))
            except BoxStop:
                raise
            except Refused as refused:
                full = (refused.details or {}).get("reason") == "memory_full"
                said = "this workflow or agent already keeps the most keys it may"
                raise _Failure(
                    refused.code, said if full else "the platform refused the call"
                ) from None
            except Unreachable:
                raise _Failure("platform.unavailable", "the memory could not be reached") from None
            output = {**output, "saved_at": output.get("saved_at") or ""}
            _check(tool.descriptor.output_schema, output, "tool.output_invalid")
        except _Failure as failure:
            # As for ``files.save_artifact``: a refusal is a known outcome.
            refused_as = "platform.internal" if failure.code == OUTCOME_UNKNOWN else failure.code
            error = ToolError(code=refused_as, message=failure.message)
            return ToolResult(error=error, untrusted=reads, duration_ms=_ms(started))
        return ToolResult(output=output, untrusted=reads, duration_ms=_ms(started))

    async def _execute_builtin(self, call: ToolCall) -> ToolResult:
        if self._builtins is not None and call.tool_id in BUILTIN_TOOL_IDS:
            return await self._builtins.execute(call)
        known = any(tool_id == call.tool_id for tool_id, _ in self._tools)
        code = "tool.version_not_found" if known else "tool.not_found"
        untrusted = call.tool_id in UNTRUSTED_RESULT_TOOLS
        return ToolResult(error=ToolError(code=code), untrusted=untrusted)

    async def _run_checked(
        self, tool: _PackageTool, given: dict[str, Any], key: str | None
    ) -> dict[str, Any]:
        descriptor = tool.descriptor
        _check(descriptor.input_schema, given, "tool.input_invalid")
        kwargs: dict[str, Any] = {}
        if descriptor.accepts_idempotency_key and key is not None:
            kwargs[IDEMPOTENCY_ARGUMENT] = key
        answer = await self._run(tool, given, kwargs)
        error = answer.get("error")
        if error is not None:
            raise self._failure(error)
        output = answer.get("output")
        if not isinstance(output, dict):
            raise _Failure("tool.output_invalid", "the tool returned no JSON object")
        _check(descriptor.output_schema, output, "tool.output_invalid")
        return output

    def _failure(self, error: object) -> _Failure:
        if not isinstance(error, dict):
            return _Failure("platform.internal", _INTERNAL)
        code = error.get("code")
        message = error.get("message", "")
        try:
            assert_known_code(code if isinstance(code, str) else "")
        except UnknownErrorCode:
            return _Failure("platform.internal", _INTERNAL)
        if code == "platform.internal":
            return _Failure("platform.internal", _INTERNAL)
        text = message[:_MESSAGE_CHARS] if isinstance(message, str) else ""
        return _Failure(str(code), text)

    @contextmanager
    def _environment(self, tool: _PackageTool) -> Iterator[dict[str, str]]:
        """The child's whole environment, for the ``with`` block (one call): nothing of the box's
        own, only this tool's routes, as the URLs of a lease on exactly those routes, and the
        lease's token as ``OAF_BROKER_TOKEN``. The lease ends with the block."""
        venv_bin = tool.package.python.parent
        env = {
            "PATH": f"{venv_bin}:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }
        names = _declared(tool.descriptor, self._tool_routes)
        given = {n: self._routes[n] for n in names if n in self._routes}
        routes = tool_route_env(names, given)
        if not routes or self._broker_token is None or self._broker_access is None:
            # No route, or no token to reach one with: the routes as they are, and no token.
            yield env | routes
            return
        kept = {n: given[n] for n in given if route_env_name(n) in routes}
        with ExitStack() as stack:
            try:
                lease = stack.enter_context(self._broker_access.lease(self._broker_token, kept))
            except ValueError:
                # A route the access will not lease (not on its broker): the call fails, the box
                # goes on, and nothing is started.
                raise _Failure("platform.internal", _INTERNAL) from None
            leased = tool_route_env(kept, lease.urls)
            yield env | leased | {BROKER_TOKEN_ENV: lease.token.get_secret_value()}

    async def _run(
        self, tool: _PackageTool, given: dict[str, Any], kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        request = json.dumps({"tool": tool.descriptor.tool_id, "input": given, "kwargs": kwargs})
        with (
            tempfile.TemporaryDirectory(prefix="oaf-tool-") as home,
            self._environment(tool) as given_env,
        ):
            env = given_env | {"HOME": home, "TMPDIR": home}
            try:
                child = await asyncio.create_subprocess_exec(
                    str(tool.package.python),
                    "-I",
                    "-B",
                    str(_HOST),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                    cwd=home,
                    # Its own session and process group: a timeout kills everything it started.
                    start_new_session=True,
                )
            except OSError:
                raise _Failure("platform.internal", _INTERNAL) from None
            try:
                raw = await asyncio.wait_for(
                    _talk(child, request.encode()), self._call_timeout(given_env)
                )
            except TimeoutError:
                raise TimeoutError("the tool call did not finish; its outcome is unknown") from None
            finally:
                # Always, finished or not: nothing the tool started outlives its call (a process
                # that leaves the group with its own setsid() is the box's to end, ADR 0019).
                _kill_group(child.pid)
                if child.returncode is None:
                    child.kill()  # the group kill failed: never wait on a live child
                    await child.wait()
        if raw is None or child.returncode != 0:
            raise _Failure("platform.internal", _INTERNAL)
        try:
            answer = json.loads(raw)
        except ValueError:
            raise _Failure("platform.internal", _INTERNAL) from None
        if not isinstance(answer, dict):
            raise _Failure("platform.internal", _INTERNAL)
        return answer

    def _call_timeout(self, env: Mapping[str, str]) -> float:
        """How long a call may take: ``timeout_s``, and ``HOST_WAIT_S`` more for a tool given the
        ``free.*`` route, which may wait that long for a person's answer about a site
        (OpenAgenticFramework#55) before its own work starts."""
        if route_env_name(FREE_WILDCARD_ROUTE) in env:
            return self._timeout_s + HOST_WAIT_S
        return self._timeout_s

    def _scrub(self, value: Any) -> Any:
        """``value`` with every remembered secret masked in every string, keys included."""
        if isinstance(value, str):
            return self._mask.mask(value)
        if isinstance(value, dict):
            return {self._mask.mask(str(k)): self._scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._scrub(v) for v in value]
        return value

    def _scrubbed(self, result: ToolResult) -> ToolResult:
        if result.output is not None:
            return result.model_copy(update={"output": self._scrub(result.output)})
        if result.error is not None:
            error = result.error.model_copy(update={"message": self._scrub(result.error.message)})
            return result.model_copy(update={"error": error})
        return result

    # ------------------------------------------------------------------ reconcile

    async def reconcile(self, call: ToolCall) -> ReconcileOutcome:
        """``tool.no_reconcile`` when the tool's manifest names no reconcile operation (built-ins
        included: they reconcile inline); else the named tool's answer, ``unknown`` when it fails
        or answers anything but a valid outcome."""
        package_tool = self._tools.get((call.tool_id, call.schema_version))
        if package_tool is None:
            builtin = self._builtins is not None and call.tool_id in BUILTIN_TOOL_IDS
            if builtin or self._mcp.knows(call.tool_id) or self._openapi.knows(call.tool_id):
                # An imported MCP or OpenAPI tool has no reconcile check (M05 amendment 5): an
                # unknown outcome waits for a person.
                raise ApiError("tool.no_reconcile", status=ERROR_CODES["tool.no_reconcile"])
            known = any(tool_id == call.tool_id for tool_id, _ in self._tools)
            code = "tool.version_not_found" if known else "tool.not_found"
            raise ApiError(code, status=ERROR_CODES[code])
        operation = package_tool.descriptor.reconcile_operation
        if operation is None:
            raise ApiError("tool.no_reconcile", status=ERROR_CODES["tool.no_reconcile"])
        checker = next(
            (
                t
                for t in self._tools.values()
                if t.package.identity == package_tool.package.identity
                and t.descriptor.tool_id == operation
            ),
            None,
        )
        if checker is None:  # the manifest's own rule makes this unreachable; fail closed
            return ReconcileOutcome(outcome="unknown")
        started = time.monotonic()
        try:
            answer = await self._run_checked(checker, call.input, call.idempotency_key)
        except (_Failure, TimeoutError):
            return ReconcileOutcome(outcome="unknown")
        outcome = answer.get("outcome")
        if outcome not in _OUTCOMES:
            return ReconcileOutcome(outcome="unknown")
        if outcome != "done":
            return ReconcileOutcome(outcome=outcome)
        result = answer.get("result")
        valid = isinstance(result, dict) and (
            schemas.violation(package_tool.descriptor.output_schema, result) is None
        )
        if not valid:
            return ReconcileOutcome(outcome="unknown")
        # Untrusted when either tool reaches outside: the checker's answer is what came back.
        untrusted = self._untrusted(package_tool) or self._untrusted(checker)
        found = self._scrubbed(
            ToolResult(output=result, untrusted=untrusted, duration_ms=_ms(started))
        )
        return ReconcileOutcome(outcome="done", result=found)


async def _talk(child: asyncio.subprocess.Process, request: bytes) -> bytes | None:
    """Send the request, read at most ``MAX_ANSWER_BYTES`` of answer, and wait for the exit.
    ``None`` when the answer is larger than that."""
    assert child.stdin is not None and child.stdout is not None
    try:
        child.stdin.write(request)
        await child.stdin.drain()
        child.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass
    chunks: list[bytes] = []
    size = 0
    while chunk := await child.stdout.read(1 << 16):
        size += len(chunk)
        if size > MAX_ANSWER_BYTES:
            _kill_group(child.pid)
            await child.wait()
            return None
        chunks.append(chunk)
    await child.wait()
    return b"".join(chunks)


#: The platform package's tools that reach a builder's allowed hosts through credential-free
#: routes (C41), which a manifest cannot declare (its ``hosts`` are fixed, an agent's are not).
#: The value says whether the tool also takes an HTTP connection's route (template ``http``, the
#: route ``<connection_id>.http``): the ``http.*`` tools reach a path under an HTTP connection too,
#: ``web.fetch`` and ``rss.read`` only allowed hosts. No other connection's route reaches them.
HTTP_ROUTE_TEMPLATE = "http"
FREE_ROUTE_TOOLS: dict[str, bool] = {
    "http.get": True,
    "http.request": True,
    "web.fetch": False,
    "rss.read": False,
}

#: Route templates of the connection kinds the kernel ships, by kind. ``imap_smtp``'s are the
#: broker's two mail routes (M10 section 3 *Mail routes*, OpenAgenticFramework#382, #668).
_KIND_TEMPLATES: dict[str, frozenset[str]] = {
    GITHUB_TOKEN.kind: frozenset(t.name for t in GITHUB_TOKEN.route_templates),
    "imap_smtp": frozenset({"mail_read", "mail_send"}),
}
#: The platform package's tools that take only some of their kind's templates (#668 review round
#: 1): ``email.read`` and ``email.find_sent`` only read, so they get ``mail_read`` and never the
#: route that sends; ``email.send`` gets ``mail_send`` and never the one that reads.
_TOOL_TEMPLATES: dict[str, frozenset[str]] = {
    "email.read": frozenset({"mail_read"}),
    "email.find_sent": frozenset({"mail_read"}),
    "email.send": frozenset({"mail_send"}),
}


def _declared(
    descriptor: ToolDescriptor, tool_routes: Mapping[str, tuple[str, ...]]
) -> tuple[str, ...]:
    bound = tool_routes.get(descriptor.tool_id, ())
    if descriptor.connection_kind is None and not descriptor.hosts:
        connection_too = FREE_ROUTE_TOOLS.get(descriptor.tool_id)
        if connection_too is None or not _platform_package(descriptor):
            return ()
        return tuple(
            r
            for r in bound
            if r.startswith(FREE_ROUTE_PREFIX)
            or (connection_too and r.rpartition(".")[2] == HTTP_ROUTE_TEMPLATE)
        )
    templates = _KIND_TEMPLATES.get(descriptor.connection_kind or "")
    if templates is None or descriptor.hosts:
        return bound
    if _platform_package(descriptor) and descriptor.tool_id in _TOOL_TEMPLATES:
        # A platform tool gets only the templates its own requests need: reading mail never
        # carries the route that sends it.
        templates = templates & _TOOL_TEMPLATES[descriptor.tool_id]
    return tuple(r for r in bound if r.rpartition(".")[2] in templates)


def _platform_package(descriptor: ToolDescriptor) -> bool:
    """A tool of a package the platform publisher signed (``prepare_box`` verified the
    signature chains to an approved root for the publisher the package name starts with)."""
    package = descriptor.package or ""
    return descriptor.source == "extension" and package.split("/", 1)[0] == PLATFORM_PUBLISHER


#: The media types ``content`` may be stored as besides ``text/*``: it is a string, so it can carry
#: text only. A ``+json`` or ``+xml`` structured suffix is text as well (RFC 6839).
_TEXT_APPLICATION_TYPES = frozenset(
    {"application/json", "application/xml", "application/yaml", "application/x-ndjson"}
)
_CONTENT_DEFAULT_TYPE = "text/plain"


def _is_text_type(content_type: str) -> bool:
    kind, _, subtype = content_type.lower().partition("/")
    return (
        kind == "text"
        or content_type.lower() in _TEXT_APPLICATION_TYPES
        or (kind == "application" and subtype.endswith(("+json", "+xml")))
    )


def _artifact_from_content(given: Mapping[str, Any]) -> tuple[str, str, bytes | None]:
    """``(name, content_type, data)`` of a ``files.save_artifact`` call: ``data`` is the UTF-8 of
    ``content``, or ``None`` for a call naming a workspace ``path`` (whose name and type the caller
    fills from the file). Exactly one of the two is given; the schema cannot say so, because a
    top-level ``oneOf`` does not reach every provider as written (OpenAgenticFramework#740)."""
    name = str(given.get("name") or "")
    content_type = str(given.get("content_type") or "")
    has_path, has_content = "path" in given, "content" in given
    if has_path == has_content:
        raise _Failure("tool.input_invalid", "give exactly one of path and content")
    if has_path:
        return name, content_type, None
    if not name:
        raise _Failure("tool.input_invalid", "content needs a name")
    content_type = content_type or _CONTENT_DEFAULT_TYPE
    if not _is_text_type(content_type):
        raise _Failure("tool.input_invalid", "content is text: give a text content_type")
    try:
        data = str(given["content"]).encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate, which JSON can carry and UTF-8 cannot
        raise _Failure("tool.input_invalid", "content is not valid text") from None
    if len(data) > MAX_CONTENT_BYTES:
        raise _Failure(
            "tool.file_too_large",
            f"files.save_artifact stores at most {MAX_CONTENT_BYTES} bytes of content",
        )
    return name, content_type, data


def _read_workspace_file(workspace: str | Path, given: str) -> bytes:
    try:
        real = Workspace(workspace).resolve(given)
    except ToolFailure as failure:
        raise _Failure(failure.code, failure.message) from None
    too_large = f"files.save_artifact stores at most {MAX_ARTIFACT_BYTES} bytes"
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise _Failure("tool.input_invalid", "there is no file at that path") from None
    except OSError:
        raise _Failure("tool.input_invalid", "the path is not a regular file") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise _Failure("tool.input_invalid", "the path is not a regular file")
    with os.fdopen(fd, "rb") as handle:
        if info.st_size > MAX_ARTIFACT_BYTES:
            raise _Failure("tool.file_too_large", too_large)
        data = handle.read(MAX_ARTIFACT_BYTES + 1)
    if len(data) > MAX_ARTIFACT_BYTES:  # grew after the size check
        raise _Failure("tool.file_too_large", too_large)
    return data


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _untrusted(descriptor: ToolDescriptor) -> bool:
    return (
        descriptor.tool_id in UNTRUSTED_RESULT_TOOLS
        or descriptor.connection_kind is not None
        or bool(descriptor.hosts)
    )


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _check(schema: dict[str, Any], value: Any, code: str) -> None:
    """Validate through ``oaf_box.schemas``: no reference is ever fetched, and a schema that
    cannot be applied (a remote ``$ref``, say) is a failed result, never an exception."""
    rule = schemas.violation(schema, value)
    if rule is not None:
        # The rule that failed and, for an input, the schema's own names of what it wanted: never
        # a key or a value of the input or output, which may be outside content or hold a secret.
        side = "input" if code == "tool.input_invalid" else "output"
        detail = schemas.explain(schema, value) if side == "input" else ""
        raise _Failure(code, schemas.message(side, rule, detail))


def _uv_bin() -> Path:
    from uv import find_uv_bin

    return Path(find_uv_bin())
