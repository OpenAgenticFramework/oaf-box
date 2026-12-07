# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""One tool call for one item, through the in-box tool library and, for a write, M9's ledger.

* A ``read`` tool runs directly.
* A result, of a read or a write, is marked untrusted when the tool has a connection or hosts, when
  the step was given a route (or when the library says so), and the executor then reports
  ``run.input.marked_untrusted``. An error, a timeout and a failed reconcile are reported too: what
  is outside chose them, and a workflow can branch on them.
* Every ``write_act`` call goes through ``beginOperation`` with M9's key for
  ``(run, step_id, item_index)`` and the ``args_digest`` of the **resolved** input, and the
  executor follows the decision (repo rule 6): ``proceed`` calls the tool once and records the
  outcome; ``return_result`` answers from the ledger without calling; ``reconcile`` runs the tool's
  reconcile and records what it found (once an entry is ``outcome_unknown`` the box never makes
  that effect again for that item: not found fails the item); ``await_approval`` stops the
  executor, because the run now waits for a person and the step comes back at the next claim as a
  new attempt; ``rejected`` is this item's failure; ``refused_stale`` stops the box. A call that
  times out is ``outcome_unknown``: it is never repeated by the box; M9's next decision says what
  happens, and only a reconcile can settle it.
* A tool whose effect the library does not know is treated as ``write_act``: the ledger is the safe
  side.

Nothing here logs or reports a tool's error message (it may hold data): a failure is the catalogue
code ``step.tool_error`` with the tool's error **code** in its details.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from oaf_kernel.contracts.m05_tools import (
    PLATFORM_PUBLISHER,
    UNTRUSTED_RESULT_TOOLS,
    ReconcileOutcome,
    ToolCall,
    ToolDescriptor,
    ToolResult,
)
from oaf_kernel.contracts.m09_orchestrator import (
    LedgerDecision,
    OperationOutcome,
    ProposedCall,
    ToolPin,
)

from oaf_box.agent.client import BoxClient, args_digest
from oaf_box.agent.errors import StaleFencing, Unreachable
from oaf_box.library.ledger import outcome_of

__all__ = [
    "LEDGER_ROUNDS",
    "AwaitingPerson",
    "ItemFailed",
    "StepTools",
    "ToolRunnerLike",
]

#: A write follows the ledger's answers; this many rounds is past every path it has (proceed,
#: unknown, reconcile not found, proceed again, answered).
LEDGER_ROUNDS = 6


class ToolRunnerLike(Protocol):
    """The part of M05's ``ToolRunner`` the executor uses (``BoxToolRunner`` in a box)."""

    @property
    def descriptors(self) -> tuple[ToolDescriptor, ...]: ...

    async def execute(self, call: ToolCall) -> ToolResult: ...

    async def reconcile(self, call: ToolCall) -> ReconcileOutcome: ...


class AwaitingPerson(Exception):
    """M9 answered ``await_approval``: the run waits for a person and this box stops."""

    def __init__(self, pending_action_id: str) -> None:
        super().__init__("the run waits for a person")
        self.pending_action_id = pending_action_id


class ItemFailed(Exception):
    """This item's call failed. ``reason`` and ``tool_code`` are codes, never data."""

    def __init__(self, reason: str, tool_code: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.tool_code = tool_code

    def details(self) -> dict[str, Any]:
        found: dict[str, Any] = {"reason": self.reason}
        if self.tool_code is not None:
            found["tool_code"] = self.tool_code
        return found


Emit = Callable[[str, dict[str, Any]], None]
Reconcile = Callable[[str], Awaitable[ReconcileOutcome]]


@dataclass
class StepTools:
    """Tool calls for one step: its id, the run's client, the step's own tools (its package and
    routes alone), the per-item timeout, and whether the step was given a route."""

    client: BoxClient
    runner: ToolRunnerLike
    step_id: str
    timeout_s: float
    emit: Emit
    routed: bool = False
    #: A mark was emitted and may not be stored yet (``_mark``, ``_begin``).
    _unstored_mark: bool = field(default=False, init=False)

    def _outside(self, descriptor: ToolDescriptor | None) -> bool:
        """Whether what this step's tool answers is outside content whatever the result says."""
        return self.routed or (
            descriptor is not None
            and (descriptor.connection_kind is not None or bool(descriptor.hosts))
        )

    def _replay_untrusted(self, descriptor: ToolDescriptor | None) -> bool:
        """Whether a result answered from the ledger is untrusted. The entry does not carry what
        the result said of itself, so this fails closed: trusted only when the tool is of a package
        the platform publisher signed (verified when it was prepared), is none of the tools whose
        results always are untrusted, and the step reaches nothing outside. Anything else, an
        unknown tool included, is untrusted."""
        if descriptor is None or self._outside(descriptor):
            return True
        publisher = (descriptor.package or "").split("/", 1)[0]
        ours = descriptor.source == "extension" and publisher == PLATFORM_PUBLISHER
        return not ours or descriptor.tool_id in UNTRUSTED_RESULT_TOOLS

    def _descriptor(self, pin: ToolPin) -> ToolDescriptor | None:
        for descriptor in self.runner.descriptors:
            if (descriptor.tool_id, descriptor.schema_version) == (pin.tool_id, pin.schema_version):
                return descriptor
        return None

    async def call(self, pin: ToolPin, args: dict[str, Any], item_index: int) -> dict[str, Any]:
        """The tool's output for this item, or ``ItemFailed`` / ``AwaitingPerson``."""
        descriptor = self._descriptor(pin)
        if descriptor is not None and descriptor.effect == "read":
            return await self._read(pin, descriptor, args, item_index)
        return await self._write(pin, descriptor, args, item_index)

    # ------------------------------------------------------------------ reads

    async def _read(
        self, pin: ToolPin, descriptor: ToolDescriptor, args: dict[str, Any], item_index: int
    ) -> dict[str, Any]:
        outside = self._outside(descriptor)
        self._started(pin, args, outside, None)
        try:
            result = await asyncio.wait_for(
                self.runner.execute(_call(pin, args, None)), self.timeout_s
            )
        except TimeoutError:
            self._completed(pin, None, {"code": "step.timeout"}, outside, None)
            self._mark(outside, item_index)
            raise ItemFailed("timeout") from None
        untrusted = outside or result.untrusted
        self._completed(pin, result.output, _error(result), untrusted, None)
        self._mark(untrusted, item_index)
        if result.error is not None or result.output is None:
            raise ItemFailed("tool_error", _code(result))
        return result.output

    def _mark(self, untrusted: bool, item_index: int) -> None:
        if untrusted:
            self._unstored_mark = True
            self.emit(
                "run.input.marked_untrusted",
                {
                    "step_id": self.step_id,
                    "source": "tool_result",
                    "ref": _ref(self.step_id, item_index),
                },
            )

    # ------------------------------------------------------------------ writes

    async def _write(
        self,
        pin: ToolPin,
        descriptor: ToolDescriptor | None,
        args: dict[str, Any],
        item_index: int,
    ) -> dict[str, Any]:
        accepts_key = descriptor is not None and descriptor.accepts_idempotency_key

        async def perform(key: str) -> ToolResult:
            return await self.runner.execute(_call(pin, args, key if accepts_key else None))

        reconcile: Reconcile | None = None
        if descriptor is not None and descriptor.reconcile_operation is not None:

            async def reconcile_call(key: str) -> ReconcileOutcome:
                return await self.runner.reconcile(_call(pin, args, key if accepts_key else None))

            reconcile = reconcile_call
        return await self.ledgered(
            pin,
            args,
            item_index,
            perform,
            reconcile,
            outside=self._outside(descriptor),
            replay_untrusted=self._replay_untrusted(descriptor),
        )

    async def _begin(
        self, pin: ToolPin, digest: str, proposed: ProposedCall, item_index: int
    ) -> LedgerDecision:
        """M9's gate, asked only once every mark of this step is stored: its answer depends on
        them, and one that makes the run wait also drops this box's claim. **The only place this
        module asks it**, so no path that marks has to remember to flush. (Between steps the loop
        stores everything before it reports.)"""
        if self._unstored_mark:
            await self.client.events.flush()
            self._unstored_mark = False
        return await self.client.begin_operation(self.step_id, item_index, pin, digest, proposed)

    async def ledgered(
        self,
        pin: ToolPin,
        args: dict[str, Any],
        item_index: int,
        perform: Callable[[str], Awaitable[ToolResult]],
        reconcile: "Reconcile | None",
        *,
        outside: bool = False,
        replay_untrusted: bool = True,
    ) -> dict[str, Any]:
        """One write for this item, under M9's ledger: ``perform(key)`` makes the effect,
        ``reconcile(key)`` looks for it. The digest is of ``args`` (the resolved input).

        **Once the entry is ``outcome_unknown``, this box never makes the effect again for this
        item**, whatever M9 answers next: a timeout here, or a ``reconcile`` decision for an entry a
        lost box left. Only the reconcile's result decides: found is recorded and returned; not
        found is recorded and the item fails, so a later attempt (M9's retry or a person) makes the
        call, never this box on its own say.

        ``replay_untrusted``: whether a result answered from the ledger is untrusted
        (``_replay_untrusted``); it is unless the caller knows better."""
        digest = args_digest(args)
        # **The call travels with its digest** (oaf-orchestrator#135), and both are derived from
        # the same `args` here -- so the kernel's check that `args_digest(proposed_call.input)`
        # equals `args_digest` holds by construction rather than by two call sites agreeing.
        # `schema_version` is the **pin's**, not a constant: M9 and the engine both compare it, and
        # the digest is over the arguments only, so it cannot tell two versions of one call apart.
        proposed = ProposedCall(schema_version=pin.schema_version, input=dict(args))
        unknown_seen = False
        started = False
        for _ in range(LEDGER_ROUNDS):
            decision = await self._begin(pin, digest, proposed, item_index)
            key = decision.key
            if not started:
                self._started(pin, args, outside, key)
                started = True
            match decision.action:
                case "return_result":
                    entry = decision.entry
                    output = entry.result if entry is not None else None
                    if entry is None or entry.error is not None or not isinstance(output, dict):
                        failed = (entry.error or {}).get("code") if entry is not None else None
                        code = {"code": failed or "tool.failed"}
                        self._completed(pin, None, code, replay_untrusted, key)
                        self._mark(replay_untrusted, item_index)
                        raise ItemFailed("tool_error", failed if isinstance(failed, str) else None)
                    self._completed(pin, output, None, replay_untrusted, key)
                    self._mark(replay_untrusted, item_index)
                    return output
                case "refused_stale":
                    raise self.client._stop(StaleFencing())
                case "rejected":
                    self._completed(pin, None, {"code": "rejected"}, False, key)
                    raise ItemFailed("rejected")
                case "await_approval":
                    if decision.pending_action_id is None:
                        raise Unreachable(200, "await_approval named no pending action")
                    # M9 created the pending action and put the run in waiting (M09 rules).
                    self.client.waiting = True
                    raise AwaitingPerson(decision.pending_action_id)
                case "reconcile":
                    unknown_seen = True
                    try:
                        found, from_outside = await self._reconcile(reconcile, key)
                    except ItemFailed:
                        self._mark(outside and reconcile is not None, item_index)
                        raise
                    untrusted = outside or from_outside
                    self._completed(pin, found, None, untrusted, key)
                    self._mark(untrusted, item_index)
                    return found
                case "proceed":
                    if unknown_seen:
                        raise ItemFailed("outcome_unknown")
                    try:
                        result = await asyncio.wait_for(perform(key), self.timeout_s)
                    except TimeoutError:
                        # It may or may not have taken effect: only the ledger may say what next.
                        unknown_seen = True
                        self._mark(outside, item_index)
                        await self.client.complete_operation(
                            key,
                            OperationOutcome(state="outcome_unknown", error={"code": "timeout"}),
                        )
                        continue
                    if result.outcome_unknown:
                        # The runner's own word for the same thing (M05, OpenAgenticFramework#629).
                        unknown_seen = True
                        self._mark(outside or result.untrusted, item_index)
                        await self.client.complete_operation(key, outcome_of(result))
                        continue
                    await self.client.complete_operation(key, outcome_of(result))
                    untrusted = outside or result.untrusted
                    self._completed(pin, result.output, _error(result), untrusted, key)
                    self._mark(untrusted, item_index)
                    if result.error is not None or result.output is None:
                        raise ItemFailed("tool_error", _code(result))
                    return result.output
        raise ItemFailed("ledger_unsettled")

    async def _reconcile(
        self, reconcile: "Reconcile | None", key: str
    ) -> tuple[dict[str, Any], bool]:
        """The effect's result when the reconcile found it (recorded ``reconciled``), and whether
        it is untrusted. Not found is
        recorded (``reconciled`` with no result) and fails the item; ``unknown``, a timeout or no
        reconcile at all fails the item and leaves the entry as it is. Never a call."""
        if reconcile is None:
            raise ItemFailed("outcome_unknown")
        try:
            outcome = await asyncio.wait_for(reconcile(key), self.timeout_s)
        except TimeoutError:
            raise ItemFailed("outcome_unknown") from None
        if outcome.outcome == "done" and outcome.result is not None and outcome.result.output:
            recorded = outcome_of(outcome.result).model_copy(update={"state": "reconciled"})
            await self.client.complete_operation(key, recorded)
            return outcome.result.output, outcome.result.untrusted
        if outcome.outcome == "not_done":
            await self.client.complete_operation(key, OperationOutcome(state="reconciled"))
            raise ItemFailed("not_found_after_unknown")
        raise ItemFailed("outcome_unknown")

    # ------------------------------------------------------------------ events

    def _started(
        self, pin: ToolPin, args: dict[str, Any], untrusted: bool, key: str | None
    ) -> None:
        payload: dict[str, Any] = {
            "step_id": self.step_id,
            "tool_id": pin.tool_id,
            "schema_version": pin.schema_version,
            "input": args,
            "untrusted": untrusted,
        }
        if key is not None:
            payload["ledger_key"] = key
        self.emit("run.tool_call.started", payload)

    def _completed(
        self,
        pin: ToolPin,
        output: Any,
        error: dict[str, Any] | None,
        untrusted: bool,
        key: str | None,
    ) -> None:
        payload: dict[str, Any] = {
            "step_id": self.step_id,
            "tool_id": pin.tool_id,
            "schema_version": pin.schema_version,
            "output": output,
            "error": error,
            "untrusted": untrusted,
        }
        if key is not None:
            payload["ledger_key"] = key
        self.emit("run.tool_call.completed", payload)


def _call(pin: ToolPin, args: dict[str, Any], key: str | None) -> ToolCall:
    return ToolCall(
        tool_id=pin.tool_id, schema_version=pin.schema_version, input=args, idempotency_key=key
    )


def _code(result: ToolResult) -> str | None:
    return result.error.code if result.error is not None else None


def _error(result: ToolResult) -> dict[str, Any] | None:
    """The error as an event carries it: the code only (a message may hold data)."""
    return {"code": result.error.code} if result.error is not None else None


def _ref(step_id: str, item_index: int) -> str:
    return f"{step_id}:{item_index}"
