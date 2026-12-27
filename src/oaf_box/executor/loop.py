# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``ExecutorLoop``: the workflow box's step executor (P4-4b; M09 *Step work*).

``run()`` asks M9 for the next box step (``getStepWork``), runs it, reports it
(``reportStepResult``), and asks again. It ends when:

* M9 answers 204: no box step is ready (the run waits, ends, or runs a platform step);
* a ``write_act`` call answers ``await_approval``: the run now waits for a person, and the step
  comes back at the next claim as a new attempt (``client.waiting`` is set, so the box ends with 0);
* ``run_operation.stale_fencing`` comes back on any call: ``StaleFencing`` is raised and nothing
  more is sent (``BoxClient`` remembers the stop).

A ``getStepWork`` whose answer was lost is asked again **with the same Idempotency-Key**, so M9
hands back the same assignment; a ``reportStepResult`` whose answer was lost and that M9 already
advanced answers ``run.step_not_found``, which is that report, not a failure.

The executor listens on no port (ADR 0004 point 3): it only makes outgoing calls to the relay and,
through tools, to the broker.

**Steps.** The node kinds this executor runs are the data kinds (``data_nodes``), ``tool.call`` and
the box output kinds (``outputs``), each given only its own pin's package and its own routes
(``packages``); ``data.code`` is the code runner's (P4-4c). Per-item kinds in
``per_item`` mode run once per item: a failed item is one ``item_errors`` entry and the others still
deliver (P4S-25). ``all_items`` mode runs a tool or output node once, over the one resolved settings
dict. Each output port is reported inline within ``item_reference_threshold_bytes`` and as an
``ItemsRef`` above it, and also as an ``ItemsRef`` whenever reporting it inline would carry the
``reportStepResult`` body past what the API relay accepts (``MAX_REQUEST_BODY_BYTES``, 1 MiB). The
threshold defaults to 10 MB, so without that second bound a port between the two was refused with
a 413 and ended the run (oaf-box#21).
"""

import asyncio
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from functools import partial
from importlib.resources import files
from typing import Any

from oaf_kernel.contracts.m09_orchestrator import (
    MAX_EVENT_PAYLOAD_BYTES,
    Item,
    StepAssignment,
    StepError,
    StepErrorCode,
    StepResult,
)

from oaf_box.agent.client import MAX_REQUEST_BODY_BYTES, BoxClient
from oaf_box.agent.errors import Refused, TokenExpired, Unreachable
from oaf_box.agent.events import payload_bytes
from oaf_box.executor import data_nodes, outputs
from oaf_box.executor.channel import CodeChannel, Outcome
from oaf_box.executor.data_nodes import SettingInvalid
from oaf_box.executor.files import (
    FileUnreadable,
    OutputTooLarge,
    load_items,
    load_settings,
    settings_reference,
    store_port,
)
from oaf_box.executor.packages import RunTools, step_routes
from oaf_box.executor.tools import AwaitingPerson, ItemFailed, StepTools

__all__ = ["CALL_ATTEMPTS", "MAX_STEPS", "OUTPUT_PORT", "ExecutorLoop", "SUPPORTED_KINDS"]

#: The one output port of every box node kind (M08 catalogue).
OUTPUT_PORT = "main"
#: A lost answer is asked again this many times, with a growing pause, before the box gives up.
CALL_ATTEMPTS = 5
_FIRST_PAUSE_S = 0.5
# A duration with more digits than any step takes, for sizing a report before it is timed.
_WIDEST_DURATION_MS = 10**15
#: A run's step count is bounded by its limits; this is far past any of them, so a loop cannot spin.
MAX_STEPS = 100_000
SUPPORTED_KINDS = frozenset(
    {*data_nodes.DATA_KINDS, "data.code", "tool.call", *outputs.OUTPUT_KINDS}
)
#: The kinds that call the step's pinned tool.
TOOL_KINDS = frozenset({"tool.call", "output.webhook", "output.message"})
_DATA_FIELDS = ("input", "output", "line", "data")

_CATALOGUE: dict[str, str] = json.loads(
    files("oaf_kernel").joinpath("messages/en.json").read_text(encoding="utf-8")
)


def _error(code: StepErrorCode, item_index: int | None, **details: Any) -> StepError:
    """A step error with the catalogue's platform text: never data from the step."""
    return StepError(code=code, message=_CATALOGUE[code], item_index=item_index, details=details)


class _StepFailed(Exception):
    def __init__(self, error: StepError) -> None:
        super().__init__(error.code)
        self.error = error


class ExecutorLoop:
    def __init__(
        self,
        client: BoxClient,
        tools: RunTools,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        new_key: Callable[[], str] = lambda: f"step-work-{secrets.token_hex(16)}",
        channel: Callable[[BoxClient], CodeChannel] = CodeChannel,
    ) -> None:
        self.client = client
        self.tools = tools
        self._make_channel = channel
        self._channel: CodeChannel | None = None
        self._sleep = sleep
        self._new_key = new_key

    async def run(self) -> None:
        for _ in range(MAX_STEPS):
            assignment = await self._again(partial(self.client.get_step_work, self._new_key()))
            if assignment is None:
                return
            try:
                result = await self.run_step(assignment)
            except AwaitingPerson:
                # M9 drops the claim of a run that waits without a box (M09 *Waiting*): a refused
                # token now is the wait itself, and what is still queued cannot be delivered.
                try:
                    await self.client.events.flush()
                except TokenExpired:
                    pass
                return
            # Persist before notify: the step's events are stored before M9 advances past it.
            await self.client.events.flush()
            await self._report(assignment.step_id, result)
        raise Unreachable(200, "the run handed out more steps than any run may take")

    async def _again[T](self, call: Callable[[], Awaitable[T]]) -> T:
        """``call``, asked again after a lost answer; a stop or a refusal is raised at once."""
        pause = _FIRST_PAUSE_S
        for attempt in range(CALL_ATTEMPTS):
            try:
                return await call()
            except Unreachable:
                if attempt == CALL_ATTEMPTS - 1:
                    raise
                await self._sleep(pause)
                pause *= 2
        raise AssertionError("unreachable")  # pragma: no cover

    async def _report(self, step_id: str, result: StepResult) -> None:
        sent = False

        async def report() -> None:
            nonlocal sent
            try:
                await self.client.report_step_result(step_id, result)
            except Refused as refused:
                # A repeat after a lost answer: M9 already advanced past this step.
                if not (sent and refused.code == "run.step_not_found"):
                    raise
            except Unreachable:
                sent = True
                raise

        await self._again(report)

    # ------------------------------------------------------------------ one step

    def emit(self, type_: str, payload: dict[str, Any]) -> None:
        """Queue an event; a payload over M9's bound keeps its metadata and drops its data."""
        if payload_bytes(payload) > MAX_EVENT_PAYLOAD_BYTES:
            payload = {
                k: ({"omitted": "too_large"} if k in _DATA_FIELDS else v)
                for k, v in payload.items()
            }
        self.client.events.emit(type_, payload)

    async def run_step(self, assignment: StepAssignment) -> StepResult:
        started = time.monotonic()
        kind = assignment.node_kind.slug
        try:
            if kind not in SUPPORTED_KINDS:
                raise _StepFailed(_error("step.tool_error", None, reason="kind_not_supported"))
            try:
                items = await load_items(self.client, assignment.items)
                resolved = settings_reference(assignment.items, assignment.resolved_settings)
                settings = await load_settings(self.client, resolved, len(items))
            except FileUnreadable:
                raise _StepFailed(_error("step.file_unreadable", None)) from None
            produced, item_errors = await self._apply(assignment, kind, items, settings)
        except _StepFailed as failed:
            return StepResult(
                status="failed",
                outputs={},
                error=failed.error,
                duration_ms=_ms(started),
                tokens=None,
            )
        inline_limit = min(
            assignment.item_reference_threshold_bytes, self._inline_room(item_errors)
        )
        try:
            port = await store_port(self.client, produced, inline_limit)
        except OutputTooLarge:
            return StepResult(
                status="failed",
                outputs={},
                error=_error("step.output_too_large", None),
                duration_ms=_ms(started),
                tokens=None,
            )
        return StepResult(
            status="failed" if item_errors else "succeeded",
            outputs={OUTPUT_PORT: port},
            error=None,
            item_errors=item_errors,
            duration_ms=_ms(started),
            tokens=None,
        )

    def _inline_room(self, item_errors: list[StepError]) -> int:
        """How many bytes of inline items the step's report can carry and stay within
        ``MAX_REQUEST_BODY_BYTES``: the cap less the report with an empty port. The duration is
        measured at its widest, since it is only known once the port is stored."""
        empty = StepResult(
            status="failed" if item_errors else "succeeded",
            outputs={OUTPUT_PORT: []},
            error=None,
            item_errors=item_errors,
            duration_ms=_WIDEST_DURATION_MS,
            tokens=None,
        )
        return MAX_REQUEST_BODY_BYTES - self.client.step_result_bytes(empty) + len("[]")

    async def _apply(
        self,
        assignment: StepAssignment,
        kind: str,
        items: list[Item],
        settings: list[dict[str, Any]],
    ) -> tuple[list[Item], list[StepError]]:
        tools = await self._step_tools(assignment, kind, items)
        if kind == "data.code":
            return await self._code(assignment, items)
        if kind == "data.sort":
            return self._whole(lambda: data_nodes.sort_items(items, settings)), []
        if kind == "data.aggregate":
            sent = assignment.resolved_settings
            common = sent if isinstance(sent, dict) else None
            return self._whole(lambda: data_nodes.aggregate(items, settings, common)), []
        if assignment.mode == "all_items" and kind not in data_nodes.PER_ITEM_KINDS:
            one = assignment.resolved_settings
            if not isinstance(one, dict):
                raise _StepFailed(_error("step.tool_error", None, reason="setting_invalid"))
            try:
                produced, once_ids = await self._item(assignment, tools, kind, {}, one, 0)
            except (ItemFailed, SettingInvalid) as failure:
                raise _StepFailed(_item_error(failure, None)) from None
            self._artifacts(assignment, once_ids)
            return produced, []
        out: list[Item] = []
        errors: list[StepError] = []
        file_ids: list[str] = []
        for index, (item, setting) in enumerate(zip(items, settings, strict=True)):
            try:
                produced, ids = await self._item(assignment, tools, kind, item, setting, index)
            except (ItemFailed, SettingInvalid) as failure:
                errors.append(_item_error(failure, index))
                continue
            out.extend(produced)
            file_ids.extend(ids)
        if assignment.mode == "all_items" and errors:
            # Once for all: one failure is the step's.
            raise _StepFailed(errors[0].model_copy(update={"item_index": None}))
        self._artifacts(assignment, file_ids)
        return out, errors

    async def _step_tools(
        self, assignment: StepAssignment, kind: str, items: list[Item]
    ) -> StepTools:
        """This step's tools. A route that is not its node's connection's or not this box's own, or
        a package the library refuses, fails the whole step before any item runs; a step that calls
        no tool prepares nothing."""
        timeout_s = float(assignment.timeout_s)
        called = kind in TOOL_KINDS and (bool(items) or assignment.mode == "all_items")
        pin = assignment.tool if called else None
        try:
            routes = step_routes(
                assignment.routes, self.client.tokens.broker_url, assignment.connection_id
            )
            runner = await self.tools.for_step(pin, routes, timeout_s)
        except ItemFailed as failure:
            raise _StepFailed(_item_error(failure, None)) from None
        return StepTools(
            self.client, runner, assignment.step_id, timeout_s, self.emit, routed=bool(routes)
        )

    async def _code(
        self, assignment: StepAssignment, items: list[Item]
    ) -> tuple[list[Item], list[StepError]]:
        """``data.code``: the code runner runs the source once per item, or once for all items,
        each invocation a fresh subprocess in the code container (ADR 0004)."""
        if assignment.code is None:
            raise _StepFailed(_error("step.code_error", None, reason="no_code"))
        if self._channel is None:
            self._channel = self._make_channel(self.client)
        source, timeout_s = assignment.code.source, assignment.timeout_s
        if assignment.mode == "all_items":
            outcome = await self._channel.invoke(source, items, "all_items", timeout_s)
            self._code_log(assignment, outcome, None)
            if outcome.kind is not None:
                raise _StepFailed(_code_error(outcome, None, timeout_s))
            value = outcome.value
            if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
                raise _StepFailed(_error("step.code_error", None, reason="return_type"))
            return value, []
        out: list[Item] = []
        errors: list[StepError] = []
        for index, item in enumerate(items):
            outcome = await self._channel.invoke(source, item, "per_item", timeout_s)
            self._code_log(assignment, outcome, index)
            if outcome.kind is not None:
                errors.append(_code_error(outcome, index, timeout_s))
                continue
            value = outcome.value
            if isinstance(value, dict):
                out.append(value)
            elif isinstance(value, list) and all(isinstance(v, dict) for v in value):
                out.extend(value)
            elif value is not None:
                errors.append(_error("step.code_error", index, reason="return_type"))
        return out, errors

    def _code_log(self, assignment: StepAssignment, outcome: Outcome, index: int | None) -> None:
        """The invocation's prints, and the traceback of a failure, as the node's log."""
        for text in (outcome.log, outcome.traceback):
            if text:
                line = text if index is None else f"[item {index}] {text}"
                self.emit("run.log.appended", {"step_id": assignment.step_id, "line": line})

    @staticmethod
    def _whole(apply: Callable[[], list[Item]]) -> list[Item]:
        try:
            return apply()
        except SettingInvalid as invalid:
            raise _StepFailed(
                _error("step.tool_error", None, reason="setting_invalid", setting=invalid.setting)
            ) from None

    async def _item(
        self,
        assignment: StepAssignment,
        tools: StepTools,
        kind: str,
        item: Item,
        setting: dict[str, Any],
        index: int,
    ) -> tuple[list[Item], list[str]]:
        if kind in data_nodes.PER_ITEM_KINDS:
            return data_nodes.PER_ITEM_KINDS[kind](item, setting), []
        if kind in outputs.FILE_KINDS:
            with_file, file_id = await outputs.write_file(
                self.client, tools, kind, item, setting, index
            )
            return [with_file], [file_id]
        pin = assignment.tool
        if pin is None:
            raise ItemFailed("no_tool_pinned")
        if kind == "output.webhook":
            return [await outputs.webhook(tools, pin, item, setting, index)], []
        if kind == "output.message":
            return [await outputs.message(tools, pin, item, setting, index)], []
        args = setting.get("args")
        if not isinstance(args, dict):
            raise SettingInvalid("args")
        return [await tools.call(pin, args, index)], []

    def _artifacts(self, assignment: StepAssignment, file_ids: list[str]) -> None:
        if assignment.node_kind.slug == "output.artifact" and file_ids:
            self.emit("run.output.produced", {"step_id": assignment.step_id, "file_ids": file_ids})


def _code_error(outcome: Outcome, index: int | None, timeout_s: int) -> StepError:
    """A failed invocation as a step error that names the limit it hit; the traceback is in the
    node's log, never in the error. A code error the code raised carries the exception's class
    name as ``details["exception_type"]`` (oaf-kernel#52): a built-in or standard-library class,
    or the first such base of a class the code defined; never its message."""
    match outcome.kind:
        case "timeout":
            return _error("step.timeout", index, limit="timeout_s", value=timeout_s)
        case "process_limit":
            return _error("step.process_limit", index)
        case "output_too_large":
            return _error("step.output_too_large", index, limit="output_bytes")
        case "channel_refused":
            return _error("step.code_error", index, reason=outcome.reason or "channel_refused")
    if outcome.kind == "code_error" and outcome.exception_type is not None:
        return _error("step.code_error", index, exception_type=outcome.exception_type)
    return _error("step.code_error", index)


def _item_error(failure: ItemFailed | SettingInvalid, index: int | None) -> StepError:
    if isinstance(failure, SettingInvalid):
        return _error("step.tool_error", index, reason="setting_invalid", setting=failure.setting)
    if failure.reason == "timeout":
        return _error("step.timeout", index)
    return _error("step.tool_error", index, **failure.details())


def _ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))
