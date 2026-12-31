# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``AssistantToolExecutor``: the ``oaf/assistant`` tools in the box, one public call per log line.

**Where the code runs, and why.** The assistant's tools call the public API with the run's own
credential (M15 section 3, R12). That token lives in the box agent's process, read from its tmpfs
file (repo rule 2): it is never put in an environment variable, so it is never handed to a child
process the way a built-in tool is handed its routes. The tool modules therefore run **in this
process**, and only through ``Ctx.call``, which can reach nothing but the operations their own
steps name (``_api.STEPS``). The signed package is still what decides what is offered: the
executor is built with the descriptors of the **verified** ``oaf/assistant`` mount
(``verified_descriptors``), so a tool not in that manifest is ``tool.not_found`` and every input
and output is checked against its schemas (``oaf_box.schemas``, which never fetches a ``$ref``).
The wheel's modules are byte for byte the modules here (``tests/assistant_tools``).

**One line per API call** (rule 1, the live log pane): every public call a tool makes is reported
as its own ``run.tool_call.started`` / ``.completed`` pair, named for the step that made it (a
section 3 tool name, or ``<tool>.<step>``), with that call's parameters and answer; the change
record (``assistant.record_change``) is bookkeeping and is not shown. An engine that runs these
tools through this executor must not report a second pair for the same call
(``REPORTS_TOOL_CALLS``).

**Untrusted output is marked.** The results of ``tools.find``, ``tools.describe``,
``apis.describe``, ``runs.get``, ``runs.events``, ``connections.list`` and
``workflows.check_expression`` carry text written outside the tenant's people (a publisher's, an
MCP server's or an API description's text, a run's tool results and model
output, a provider's account labels, a previewed item): those results are ``untrusted``, their
lines say so, and the first such result of each call reports ``run.input.marked_untrusted``
(repo rule 9).

**Failures are results** (repo rule 9): a refusal is ``ToolResult.error`` with the API's code and a
fixed message (never the API's text) followed by the names its ``details`` give -- each error's
location and rule, a field, a setting, a reason -- never a value (``refusal_text``,
OpenAgenticFramework#704), and so is every other failure of one call, so the model can
tell the person what failed and the run goes on (OpenAgenticFramework#627). A write that may have
reached the API without an answer saying what happened (a timeout, a 5xx, an answer that could not
be read) is ``OutcomeUnknown``: still an error result, with ``outcome_unknown`` set and code
``tool.outcome_unknown`` (OpenAgenticFramework#629), so the engine records it ``outcome_unknown`` in
M9's ledger and never sends it again on its own; its message says the platform may have saved it
and the state must be read before trying again. The one exception is a stop answer
(``run_operation.stale_fencing``, ``auth.unauthenticated``), raised at once (repo rule 10).
"""

import os
import re
import tempfile
import time
import zipfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from oaf_kernel.contracts.m05_tools import (
    OUTCOME_UNKNOWN,
    PLATFORM_PUBLISHER,
    ToolCall,
    ToolDescriptor,
    ToolError,
    ToolResult,
    TrustRoot,
)
from oaf_kernel.contracts.m09_orchestrator import MAX_EVENT_PAYLOAD_BYTES, ToolPin
from oaf_kernel.errors import UnknownErrorCode, assert_known_code
from oaf_kernel.packages import parse_manifest, safe_extract, verify_package
from oaf_kernel.packages.manifest import MANIFEST_FILE, tool_descriptors

from oaf_box import schemas
from oaf_box.agent.errors import BoxStop, Refused, Unreachable
from oaf_box.agent.events import payload_bytes
from oaf_box.assistant_tools import (
    agents,
    apis,
    connections,
    models,
    onboarding,
    runs,
    tools,
    workflows,
)
from oaf_box.assistant_tools._api import (
    RECORD_STEP,
    STEPS,
    Answer,
    Ctx,
    Failure,
    OutcomeUnknown,
)

if TYPE_CHECKING:
    from oaf_box.library import BoxToolRunner

__all__ = [
    "ENTRY_POINTS",
    "ASSISTANT_DIR_ENV",
    "INSTALLED",
    "PACKAGE_NAME",
    "REPORTS_TOOL_CALLS",
    "UNTRUSTED_TOOLS",
    "untrusted_call",
    "AssistantApi",
    "AssistantToolExecutor",
    "CodeMismatch",
    "assistant_pin",
    "assistant_tool_runner",
    "manifest_descriptors",
    "verified_descriptors",
]

PACKAGE_NAME = f"{PLATFORM_PUBLISHER}/assistant"
#: This executor reports the tool-call lines itself, one per public call.
REPORTS_TOOL_CALLS = True

Tool = Callable[[Ctx, dict[str, Any]], Awaitable[dict[str, Any]]]

#: Each tool the manifest offers -> its function. ``assistant.record_change`` is not here: the
#: changing tools call it, never the model.
ENTRY_POINTS: dict[str, Tool] = {
    "agents.list": agents.list_agents,
    "agents.get": agents.get,
    "agents.create": agents.create,
    "agents.update_draft": agents.update_draft,
    "agents.add_tool": agents.add_tool,
    "agents.remove_tool": agents.remove_tool,
    "agents.lock": agents.lock,
    "agents.request_test_run": agents.request_test_run,
    "agents.request_publish": agents.request_publish,
    "tools.find": tools.find,
    "tools.describe": tools.describe,
    "connections.list": connections.list_connections,
    "connections.request_setup": connections.request_setup,
    "runs.get": runs.get,
    "runs.events": runs.events,
    "onboarding.ask": onboarding.ask,
    "onboarding.save_profile": onboarding.save_profile,
    # Phase 4 (P4S-34)
    "workflows.create": workflows.create,
    "workflows.get": workflows.get,
    "workflows.add_node": workflows.add_node,
    "workflows.remove_node": workflows.remove_node,
    "workflows.update_node": workflows.update_node,
    "workflows.connect_nodes": workflows.connect_nodes,
    "workflows.disconnect": workflows.disconnect,
    "workflows.set_mapping": workflows.set_mapping,
    "workflows.check_expression": workflows.check_expression,
    "node_kinds.list": workflows.list_node_kinds,
    "recipes.find": workflows.find_recipes,
    "workflows.lock": workflows.lock,
    "workflows.request_test_run": workflows.request_test_run,
    "workflows.request_publish": workflows.request_publish,
    "workflows.request_triggers": workflows.request_triggers,
    # Web APIs (OpenAgenticFramework#598, part B): the kernel's ``API_PACKAGE_TOOLS``.
    "apis.describe": apis.describe,
    "apis.request_add": apis.request_add,
    # The model list (OpenAgenticFramework#653): the kernel's ``MODEL_PACKAGE_TOOLS``.
    "providers.list_models": models.list_models,
}

#: Tools whose results carry outside text, and so every step they make.
#: ``workflows.check_expression`` previews a value read from a run's or a sample's items -- when a
#: call names one; see ``untrusted_call``, which is what the executor asks per call.
UNTRUSTED_TOOLS = frozenset(
    {
        "tools.find",
        "tools.describe",
        "apis.describe",
        "runs.get",
        "runs.events",
        "connections.list",
        "providers.list_models",
        "workflows.check_expression",
    }
)

#: ``workflows.check_expression``'s inputs that name where items come from: a run's node or a pinned
#: sample. A call carrying any of them may read items, so its result is outside content.
_CHECK_SOURCE_KEYS = frozenset({"run_id", "node_id", "sample_id", "workflow_id"})
#: The one source that reads no items: a step of a draft (OpenAgenticFramework#628).
_CHECK_DRAFT_KEYS = frozenset({"expression", "workflow_id", "node_id"})
#: Every input the tool's schema declares (``additionalProperties: false``). ``item_index`` and
#: ``scope`` say which item or variable to **preview**, and the tool previews only when a source is
#: named -- with none they reach no request at all -- so on their own they read nothing.
_CHECK_KNOWN_KEYS = frozenset({"expression", "scope_shape", "item_index", "scope"}) | (
    _CHECK_SOURCE_KEYS
)


def untrusted_call(tool_id: str, args: Mapping[str, Any]) -> bool:
    """Whether **this call's** results are outside content (rule 7).

    ``UNTRUSTED_TOOLS`` answers per tool, and for every tool but one that is the answer. The
    exception is ``workflows.check_expression``: it reads items only when the call names a source
    (``run_id`` and ``node_id``, or ``sample_id``), and 143 of 148 calls on Phase 4 exit line 3
    named none -- yet each marked the run untrusted and put every later draft edit behind a
    person (OpenAgenticFramework#508, coordinator decision 2026-11-26).

    **Fail closed.** Trusted only when the call names no source key and carries no key the schema
    does not declare; input that is not a mapping is untrusted. ``item_index`` and ``scope`` alone
    do not make a call untrusted: the first live run of this rule found the model sending one of
    them beside a ``scope_shape``, and both are dropped from the only request such a call makes.
    """
    if tool_id not in UNTRUSTED_TOOLS:
        return False
    if tool_id != "workflows.check_expression":
        return True
    if not isinstance(args, Mapping):
        return True
    keys = set(args)
    if keys == _CHECK_DRAFT_KEYS:
        # A draft's step (OpenAgenticFramework#628): M08 checks against the shape the step before
        # it declares, read from the draft as ``workflows.get`` reads it, and returns field names
        # from the node-kind catalogue. No run's or sample's items are read. Exactly these keys:
        # anything beside them (a preview key, a second source) falls to the rule below.
        return False
    return bool(keys & _CHECK_SOURCE_KEYS) or not keys <= _CHECK_KNOWN_KEYS


#: The step every tool of a family may make besides its own: the draft re-read each change and
#: request starts from (rule 4).
_REREAD = {"agents.": "agents.get", "workflows.": "workflows.get"}

_INTERNAL = "the tool failed inside the box"
_REFUSED = "the platform refused the request"
_UNAVAILABLE = "the platform could not be reached"
_OMITTED = {"omitted": "too_large"}

Emit = Callable[[str, dict[str, Any]], None]


class AssistantApi(Protocol):
    """What the executor calls through: ``BoxClient`` (run token and stop rules) or a test's."""

    run_id: str

    async def call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[Any, str | None]: ...


def manifest_descriptors(manifest: bytes, identity: str) -> tuple[ToolDescriptor, ...]:
    """The descriptors of an ``oaf/assistant`` manifest; ``ValueError`` for any other package."""
    parsed = parse_manifest(manifest)
    if parsed.name != PACKAGE_NAME:
        raise ValueError("not the assistant package")
    return tuple(tool_descriptors(parsed, identity))


#: Where the code this process runs lives: the modules the signed wheel must hold byte for byte.
INSTALLED = Path(__file__).resolve().parent


class CodeMismatch(ValueError):
    """The installed tool modules are not the signed package's code: the box must not start."""


def verified_descriptors(
    mount: Path, trust: TrustRoot, *, installed: Path = INSTALLED
) -> tuple[ToolDescriptor, ...]:
    """Verify the mount with the kernel's one verifier against ``trust``, check that the code this
    process will run is the verified wheel's, and return its tools' descriptors, read from the
    verified tree. The verifier's ``ApiError`` when it does not verify; ``CodeMismatch`` when a
    module under ``installed`` differs from (or is missing in) the signed wheel; ``ValueError``
    when it is not the assistant package or its directory is misnamed."""
    return _verified(mount, trust, installed)[0]


def _verified(
    mount: Path, trust: TrustRoot, installed: Path
) -> tuple[tuple[ToolDescriptor, ...], str, str, str]:
    """``verified_descriptors``, with the verified identity, manifest version and signer's
    publisher, so a caller holding a pin can check the mount is the pinned copy."""
    signatures = [p.read_bytes() for p in sorted(mount.glob("*.sig"))]
    certificates = [p.read_bytes() for p in sorted(mount.glob("*.cert"))]
    with tempfile.TemporaryDirectory(prefix="oaf-assistant-verify-") as work:
        tree = safe_extract(mount / "package.oafx", Path(work) / "tree")
        verified = verify_package(tree, signatures, certificates, trust)
        manifest = (tree / MANIFEST_FILE).read_bytes()
        _check_code(tree, installed)
    if verified.identity.removeprefix("sha256:") != mount.name:
        raise ValueError("the mount directory is not named for its identity")
    descriptors = manifest_descriptors(manifest, verified.identity)
    return descriptors, verified.identity, verified.manifest.version, verified.signer.publisher


def _check_code(tree: Path, installed: Path) -> None:
    """Every module of the package, as this process imports it from ``installed``, equals the
    verified wheel's copy byte for byte, and the wheel holds no tool module beyond them."""
    from oaf_box.builtin.build import ASSISTANT

    wheels = sorted((tree / "wheels").glob(f"{ASSISTANT.dist}-*.whl"))
    if len(wheels) != 1:
        raise CodeMismatch("the signed package holds no single assistant wheel")
    expected = {f"{ASSISTANT.dist}/{m}.py" for m in ASSISTANT.modules}
    with zipfile.ZipFile(wheels[0]) as wheel:
        packed = {n for n in wheel.namelist() if n.startswith(f"{ASSISTANT.dist}/")}
        if packed != expected:
            raise CodeMismatch("the signed wheel's modules are not the package's")
        for module in ASSISTANT.modules:
            try:
                ours = (installed / f"{module}.py").read_bytes()
            except OSError:
                raise CodeMismatch("an installed tool module is missing") from None
            if wheel.read(f"{ASSISTANT.dist}/{module}.py") != ours:
                raise CodeMismatch("an installed tool module is not the signed code")


class AssistantToolExecutor:
    """Runs the assistant's tools for one conversation's run."""

    def __init__(
        self,
        api: AssistantApi,
        *,
        conversation_id: str,
        mode: str | None,
        descriptors: Sequence[ToolDescriptor],
        emit: Emit | None = None,
    ) -> None:
        self._api = api
        self._conversation_id = conversation_id
        self._mode = mode
        self._emit = emit
        self._descriptors = {
            (d.tool_id, d.schema_version): d
            for d in descriptors
            if d.package == PACKAGE_NAME and d.tool_id in ENTRY_POINTS
        }
        self._marked = 0

    @property
    def descriptors(self) -> tuple[ToolDescriptor, ...]:
        return tuple(self._descriptors.values())

    def knows(self, tool_id: str) -> bool:
        return any(t == tool_id for t, _ in self._descriptors)

    async def execute(self, call: ToolCall) -> ToolResult:
        started = time.monotonic()
        descriptor = self._descriptors.get((call.tool_id, call.schema_version))
        untrusted = untrusted_call(call.tool_id, call.input)
        if descriptor is None:
            code = "tool.version_not_found" if self.knows(call.tool_id) else "tool.not_found"
            return ToolResult(error=ToolError(code=code), untrusted=untrusted)
        rule = schemas.violation(descriptor.input_schema, call.input)
        if rule is not None:
            detail = schemas.explain(descriptor.input_schema, call.input)
            hint = agents.input_hint(call.tool_id, call.input)
            if hint is not None:
                detail = f"{detail}; {hint}" if detail else hint
            return self._failed(
                "tool.input_invalid", schemas.message("input", rule, detail), started
            )
        ctx = Ctx(
            send=self._sender(descriptor, untrusted),
            run_id=self._api.run_id,
            conversation_id=self._conversation_id,
            mode=self._mode,
            idempotency_key=call.idempotency_key,
        )
        try:
            output = await ENTRY_POINTS[call.tool_id](ctx, dict(call.input))
        except OutcomeUnknown as lost:
            result = self._unknown(descriptor, lost, started, untrusted)
        except Failure as failure:
            result = self._failed(failure.code, str(failure), started, untrusted)
        except (BoxStop, TimeoutError):
            raise
        except Exception:  # noqa: BLE001 - a tool's bug is a result, never the box's crash
            result = self._failed("platform.internal", _INTERNAL, started, untrusted)
        else:
            rule = schemas.violation(descriptor.output_schema, output)
            if rule is not None:
                result = self._failed(
                    "tool.output_invalid", schemas.message("output", rule), started, untrusted
                )
            else:
                result = ToolResult(output=output, untrusted=untrusted, duration_ms=_ms(started))
        if untrusted and ctx.steps:
            self._marked += 1
            self._report(
                "run.input.marked_untrusted",
                {"source": "tool_result", "ref": f"{call.tool_id}#{self._marked}"},
            )
        return result

    # ------------------------------------------------------------------ one call

    def _sender(
        self, descriptor: ToolDescriptor, untrusted: bool
    ) -> Callable[..., Awaitable[Answer]]:

        async def send(
            step: str,
            method: str,
            path: str,
            query: Mapping[str, str | int],
            body: Any,
            headers: Mapping[str, str],
        ) -> Answer:
            if not _owns(descriptor.tool_id, step):
                # A tool reaches only its own steps, the draft re-read and the change record.
                raise Failure("platform.internal", _INTERNAL)
            shown = step != RECORD_STEP
            sent = {k: v for k, v in (("query", dict(query)), ("body", body)) if v}
            sent["path"] = path
            if shown:
                self._line("run.tool_call.started", step, descriptor, "input", sent, untrusted)
            try:
                answer, request_id = await self._api.call(
                    method, path, body=body, params=dict(query) or None, headers=headers
                )
            except Refused as refused:
                code = _known(refused.code)
                if shown:
                    self._line(
                        "run.tool_call.completed",
                        step,
                        descriptor,
                        "output",
                        None,
                        untrusted,
                        error={"code": code},
                    )
                details = refused.details if isinstance(refused.details, dict) else None
                if code == "connection.not_assigned":
                    details = not_assigned_details(details)
                    text = not_assigned_text(details)
                else:
                    text = refusal_text(details)
                raise Failure(code, text, details=details) from None
            except Unreachable as lost:
                # OpenAgenticFramework#627: every failure here is this one call's error result, and
                # the run goes on. A write that may have landed (a timeout, a 5xx, an answer that
                # could not be read) says its outcome is unknown, so the model re-reads the state
                # before trying again rather than making the change twice. A read, a write that
                # never left the box, and a 4xx the platform wrote (a 429, say) are plain errors.
                code = (
                    _answered_code(lost.code) if lost.code is not None else "platform.unavailable"
                )
                if shown:
                    self._line(
                        "run.tool_call.completed",
                        step,
                        descriptor,
                        "output",
                        None,
                        untrusted,
                        error={"code": code},
                    )
                refused_before = lost.code is not None and 400 <= lost.status < 500
                if method != "GET" and lost.maybe_delivered and not refused_before:
                    raise OutcomeUnknown(code, _unknown(lost.status)) from None
                if lost.code is not None:
                    raise Failure(code, _answered(lost.status)) from None
                raise Failure("platform.unavailable", _UNAVAILABLE) from None
            if shown:
                self._line("run.tool_call.completed", step, descriptor, "output", answer, untrusted)
            return Answer(body=answer, request_id=request_id)

        return send

    # ------------------------------------------------------------------ events

    def _line(
        self,
        type_: str,
        step: str,
        descriptor: ToolDescriptor,
        field: str,
        value: Any,
        untrusted: bool,
        *,
        error: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "tool_id": step,
            "schema_version": descriptor.schema_version,
            field: value,
            "untrusted": untrusted,
        }
        if type_ == "run.tool_call.completed":
            payload["error"] = error
        if payload_bytes(payload) > MAX_EVENT_PAYLOAD_BYTES:
            payload[field] = _OMITTED
        self._report(type_, payload)

    def _report(self, type_: str, payload: dict[str, Any]) -> None:
        if self._emit is not None:
            self._emit(type_, payload)

    def _unknown(
        self, descriptor: ToolDescriptor, lost: OutcomeUnknown, started: float, untrusted: bool
    ) -> ToolResult:
        """A write nobody can say landed: the field and its code, never a plain failure (M05,
        OpenAgenticFramework#629). The message is for the model; the ledger reads the field. A
        read tool has no effect to ask about, so its call stays the plain error it carries."""
        if descriptor.effect == "read":
            return self._failed(lost.code, str(lost), started, untrusted)
        return ToolResult(
            error=ToolError(code=OUTCOME_UNKNOWN, message=str(lost)),
            outcome_unknown=True,
            untrusted=untrusted,
            duration_ms=_ms(started),
        )

    def _failed(
        self, code: str, message: str, started: float, untrusted: bool = False
    ) -> ToolResult:
        return ToolResult(
            error=ToolError(code=_known(code), message=message),
            untrusted=untrusted,
            duration_ms=_ms(started),
        )


def _known(code: str) -> str:
    """``code`` when a plain failure may carry it. ``tool.outcome_unknown`` is never one: it goes
    with ``outcome_unknown`` (``_unknown``), and the kernel refuses it alone, which would raise out
    of ``execute`` for an answer that named it."""
    if code == OUTCOME_UNKNOWN:
        return "platform.internal"
    try:
        assert_known_code(code)
    except UnknownErrorCode:
        return "platform.internal"
    return code


def _answered_code(code: str) -> str:
    """The code of an error the platform answered while it could not serve the call: its own
    code when this release declares it, else ``platform.unavailable`` -- the call was answered
    as not served, which is what that code says, and a code nobody declared is never repeated."""
    try:
        assert_known_code(code)
    except UnknownErrorCode:
        return "platform.unavailable"
    return code


def _answered(status: int) -> str:
    """Fixed text for that error, naming the HTTP status (an ``int`` read from the status line,
    never the body), so the model can tell the person the platform failed and how."""
    return f"the platform could not complete the request (http {int(status)})"


def _unknown(status: int) -> str:
    """Fixed text for a write whose outcome is unknown: what to do before trying again."""
    said = f"http {int(status)}" if status else "no answer"
    return (
        "the outcome is unknown: the platform may have saved this; check before retrying "
        f"(read the target or its pending actions first) ({said})"
    )


#: A name that may be repeated to the model from a refusal's ``details``: a field, a setting, a
#: reason token or an error type. No space, quote or punctuation a sentence needs, so no sentence.
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\[\]-]{0,79}")
#: One part of an error's ``loc``: a property name. A part that is not one is not said.
_PART = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
#: The gateway's first ``loc`` part says where in the request, which the model did not write.
_WHERE = frozenset({"body", "query", "path", "header"})
_ERRORS_SHOWN = 5
#: The parts of one location said, the errors read and the characters of the listed errors: a
#: refusal's ``details`` is the other side's, so what is read of it and said from it is bounded.
_LOC_PARTS = 8
_ERRORS_READ = 50
_ERRORS_CHARS = 600
#: A plain ``details`` key whose value names the cause (OpenAgenticFramework#704), in the order
#: said: what was refused, then why.
_NAMED_KEYS = ("field", "setting", "reason")


def _plain(value: Any) -> str | None:
    # fullmatch, never match with ``$``: ``$`` also matches before a final newline.
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def _location(loc: Any, extra: bool) -> str | None:
    """``graph.nodes[2].settings.model`` from a pydantic ``loc``, or ``None`` when a part is not
    a plain name or index. For ``extra_forbidden`` the last part is the caller's own key, so the
    location is its parent and the key is never said. A location deeper than ``_LOC_PARTS`` is
    its first parts and ``...``: only those are read, whatever the length of ``loc``."""
    if not isinstance(loc, list):
        return None
    start = 1 if loc and isinstance(loc[0], str) and loc[0] in _WHERE else 0
    end = len(loc) - 1 if extra else len(loc)
    cut = end - start > _LOC_PARTS
    said = ""
    for part in loc[start : min(end, start + _LOC_PARTS)]:
        if type(part) is int and 0 <= part < 100_000:
            said += f"[{part}]"
        elif isinstance(part, str) and _PART.fullmatch(part):
            said += f".{part}" if said else part
        else:
            return None
    if not said:
        return None
    return f"{said}..." if cut else said


def _errors_text(errors: Any) -> str | None:
    if not isinstance(errors, list):
        return None
    lines: list[str] = []
    for entry in errors[:_ERRORS_READ]:
        if not isinstance(entry, dict):
            continue
        try:
            kind = _plain(entry.get("type"))
            if kind is None or not kind.islower():
                continue
            extra = kind == "extra_forbidden"
            where = _location(entry.get("loc"), extra)
        except Exception:  # noqa: BLE001 - one unreadable error is skipped, never the others
            continue
        if where is None:
            continue
        lines.append(
            f"{where}: a field that is not allowed ({kind})" if extra else f"{where}: {kind}"
        )
    if not lines:
        return None
    shown: list[str] = []
    size = 0
    for line in lines[:_ERRORS_SHOWN]:
        if shown and size + len(line) > _ERRORS_CHARS:
            break
        shown.append(line)
        size += len(line) + 2
    rest = len(lines) - len(shown) + max(len(errors) - _ERRORS_READ, 0)
    return "; ".join(shown + ([f"and {rest} more"] if rest > 0 else []))


def refusal_text(details: Mapping[str, Any] | None) -> str:
    """What the model is told of an API refusal no tool rewords (OpenAgenticFramework#704): the
    fixed text, then what ``details`` names, from names only. Each error of the gateway's
    ``{"errors": [{"loc", "type"}]}`` is its location and its rule; a ``field``, ``setting`` or
    ``reason`` that is a plain name is said by its key. ``msg`` and ``input`` render the caller's
    value, so they are never read; nor is any other key, nor any value that is not a plain name.
    A refusal that names nothing keeps the fixed text alone."""
    if not details:
        return _REFUSED
    try:
        listed = _errors_text(details.get("errors"))
        named = [
            f"{key}: {value}"
            for key in _NAMED_KEYS
            if (value := _plain(details.get(key))) is not None
        ]
    except Exception:  # noqa: BLE001 - the refusal is what the model needs, never a crash here
        return _REFUSED
    text = f"{_REFUSED}: {listed}" if listed else _REFUSED
    return f"{text} ({'; '.join(named)})" if named else text


#: A connection id that may be repeated from a refusal: the public id shape, nothing else.
_CONNECTION_ID = re.compile(r"conn_[0-9a-f]{32}")


#: An agent or workflow id that may be kept from a refusal: its public shape, nothing else.
_TARGET_ID = re.compile(r"(agt|wf)_[0-9a-f]{32}")


def not_assigned_details(details: Mapping[str, Any] | None) -> dict[str, Any]:
    """``connection.not_assigned``'s details with only the ids kept, each of its public shape
    (OpenAgenticFramework#754): ``connection_name`` is text a person wrote, and a tool reading the
    details could repeat it to the model, so it and any other key are dropped here, once."""
    given = details or {}
    kept: dict[str, Any] = {}
    if isinstance(c := given.get("connection_id"), str) and _CONNECTION_ID.fullmatch(c):
        kept["connection_id"] = c
    if given.get("target_kind") in ("agent", "workflow"):
        kept["target_kind"] = given["target_kind"]
    if isinstance(t := given.get("target_id"), str) and _TARGET_ID.fullmatch(t):
        kept["target_id"] = t
    return kept


def not_assigned_text(details: Mapping[str, Any] | None) -> str:
    """``connection.not_assigned`` in words the model can act on (OpenAgenticFramework#754): the
    connection by id (never ``connection_name``, which a person wrote and could carry
    instructions), that the assistant cannot assign it, and who assigns it and where. Measured
    live, the assistant told an admin they could not assign and that it did not know where."""
    where = connections.WHERE_TO_ASSIGN
    found = (details or {}).get("connection_id")
    named = f" {found}" if isinstance(found, str) and _CONNECTION_ID.fullmatch(found) else ""
    return (
        f"{_REFUSED}: the restricted connection{named} is not assigned to this agent or workflow, "
        "so it may not use it. You cannot assign it. Tell the person: the connection's creator or "
        f"a workspace admin assigns it in {where}; then try again"
    )


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


#: Reads a tool makes of another family, beyond its own draft re-read: a workflow test run reads
#: each agent its draft calls, to refuse a test before the agent is published
#: (OpenAgenticFramework#733).
#: A publish request reads its draft's latest test run (``runs.get.list``) before it creates a card
#: and before the confirmed publish (OpenAgenticFramework#750). A workflow publish request also
#: reads each agent its steps call and each step tool's effect (``agents.get``,
#: ``tools.describe``), to say before a card that every unattended run would wait for a person
#: (OpenAgenticFramework#788); only the effect of a description is used, never its text. It reads
#: that test run (``runs.get``) to refuse a card when its output is empty.
#: ``runs.get`` reads an ended run's events for its failed tool calls. ``workflows.get`` and both
#: workflow requests read each step's agent to say when it has unpublished changes.
#: ``workflows.set_mapping`` and ``workflows.connect_nodes`` read the step's agent to refuse an
#: ``input`` mapping into an agent that declares no input fields. ``workflows.request_test_run``
#: reads a step agent's latest test (``runs.get.list``) when it asks for that agent's publish.
_CROSS_READS: dict[str, frozenset[str]] = {
    "workflows.get": frozenset({"agents.get"}),
    "workflows.request_test_run": frozenset({"agents.get", "runs.get.list"}),
    "workflows.set_mapping": frozenset({"agents.get"}),
    "workflows.connect_nodes": frozenset({"agents.get"}),
    "agents.request_publish": frozenset({"runs.get.list"}),
    "runs.get": frozenset({"runs.events"}),
    "workflows.request_publish": frozenset(
        {"runs.get.list", "runs.get", "agents.get", "tools.describe"}
    ),
}


def _owns(tool_id: str, step: str) -> bool:
    """Whether ``tool_id`` may make ``step``: its own name or ``<tool_id>.<step>``; for an agent
    or a workflow tool, its family's draft re-read (``agents.get``, ``workflows.get``) and the
    change record; and the reads ``_CROSS_READS`` names. ``node_kinds.list`` reads the catalogue
    only."""
    if step not in STEPS:
        return False
    if step == tool_id or step.startswith(tool_id + "."):
        return True
    if step in _CROSS_READS.get(tool_id, ()):
        return True
    return any(
        tool_id.startswith(family) and step in (reread, RECORD_STEP)
        for family, reread in _REREAD.items()
    )


#: A development fallback only (M15 section 3, *The ``oaf/assistant`` package*, amended
#: 2026-11-20, oaf-orchestrator#6): when set, the directory that holds the pinned copy's mount
#: (``<dir>/<64 hex>``) in place of the runner's ``/oaf/packages``. It never supplies a package the
#: run did not pin: the mount found there must have the pin's identity digest and verify as the
#: runner's mount does. No released image sets it, and there is no default.
ASSISTANT_DIR_ENV = "OAF_ASSISTANT_DIR"


def assistant_pin(pins: Sequence[ToolPin]) -> tuple[str, str]:
    """``(version, identity_digest)`` of the one ``oaf/assistant`` copy an assistant run's tool
    pins name. ``ValueError`` when there is no pin (no pin, no tools from anywhere), when a pin
    names another package or no identity, or when the pins name more than one copy."""
    if not pins:
        raise ValueError("an assistant run's spec pins no oaf/assistant package")
    copies = set()
    for pin in pins:
        if pin.package != PACKAGE_NAME:
            raise ValueError("an assistant run's tools are pinned to oaf/assistant only")
        if not pin.package_version or not pin.identity_digest:
            raise ValueError("an assistant tool pin names no stored copy")
        copies.add((pin.package_version, pin.identity_digest))
    if len(copies) != 1:
        raise ValueError("an assistant run's tools are pinned to one copy of oaf/assistant")
    return copies.pop()


def assistant_tool_runner(
    client: Any,
    *,
    conversation_id: str,
    mode: str | None,
    pins: Sequence[ToolPin],
    env: Mapping[str, str] | None = None,
    installed: Path = INSTALLED,
    emit: Emit | None = None,
    packages_dir: Path | None = None,
    trust_dir: Path | None = None,
) -> "BoxToolRunner":
    """An assistant run's tool library, built as production builds it, from the run's own
    ``oaf/assistant`` pin (M15 section 3, amended 2026-11-20, oaf-orchestrator#6):

    * the mount of the pinned copy, ``/oaf/packages/<64 hex>`` as the runner mounts any pinned
      package (``OAF_ASSISTANT_DIR``, only when set, moves only where that directory is looked
      for);
    * verified against the run's mounted trust root (``/oaf/trust``), signed by publisher ``oaf``,
      with the pin's identity digest and version;
    * the installed code checked against the verified wheel;
    * the executor reporting through the run's own event sender, or through ``emit`` when the
      caller has one (an engine that sends every event of the run through its own sink, in order,
      passes it; oaf-engines#5).

    ``mode`` is the conversation's, as the run's input names it. It has no default: a caller that
    forgot it would otherwise be refused, or let through, without anybody seeing why.

    Raises (the box must not start) when the spec pins no copy, the mount is missing, there is no
    trust root, or anything fails to verify or differs from the pin."""
    from oaf_box.library import PACKAGES_DIR, TRUST_DIR, BoxToolRunner, read_trust_root
    from oaf_box.library.prepare import mount_dir

    version, identity = assistant_pin(pins)
    values = os.environ if env is None else env
    fallback = values.get(ASSISTANT_DIR_ENV, "")
    directory = Path(fallback) if fallback else (packages_dir or PACKAGES_DIR)
    mount = mount_dir(directory, identity)
    if not mount.is_dir() or mount.is_symlink():
        raise ValueError("the pinned assistant package is not mounted")
    trust = read_trust_root(trust_dir or TRUST_DIR)
    descriptors, verified, verified_version, publisher = _verified(mount, trust, installed)
    if verified != identity or verified_version != version:
        raise ValueError("the mounted assistant package is not the pinned copy")
    if publisher != PLATFORM_PUBLISHER:
        raise ValueError("the assistant package is signed by the platform publisher only")
    executor = AssistantToolExecutor(
        client,
        conversation_id=conversation_id,
        mode=mode,
        descriptors=descriptors,
        emit=client.events.emit if emit is None else emit,
    )
    return BoxToolRunner(assistant=executor)
