# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The diagnostic task's box side: run the script the run was started with, action by action.

The box reads its own run (``getRun``) for the script, validates the whole of it before any event
(``ScriptInvalid`` reports one ``run.engine.failed`` and runs nothing), then reads its own events
and **resumes after the last action it reported done** (P2-G32): after each action it reports
``run.progress.reported`` with ``message = "diag:<n>:done"``. An action between two reports may
repeat once; a ledgered effect still happens once, because the ledger, not the box, decides
(repo rule 6).

Two actions make the run wait, and M9 stops a waiting box when the engine can resume (the
diagnostic's can): ``wait_for_approval`` reports ``diag:<n>:started`` **before** it creates its
``workflow_approval``, so a resumed box finds the action it made (the first
``run.pending_action.created`` after that marker) instead of making a second one; ``start_child``
is keyed (``Idempotency-Key``), so a repeat returns the same child. A ``side_effect``'s deliberate
failure (``then``) reports ``diag:<n>:then`` before it acts, so it happens once per action.

Every event is box-reportable (M09 section 4); M9 decides every transition. Error codes in
``run.engine.failed`` are kernel catalogue codes, so both languages have their text.
"""

import argparse
import asyncio
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from oaf_kernel.contracts.m09_orchestrator import (
    OperationOutcome,
    PendingActionCreate,
    ProposedCall,
    ToolPin,
)

from oaf_box.agent.client import BoxClient, args_digest
from oaf_box.agent.errors import (
    EXIT_OK,
    EXIT_SOFTWARE,
    DeliberateCrash,
    NoBrokerRoute,
    StaleFencing,
    Unreachable,
)
from oaf_box.agent.main import run_box
from oaf_box.diagnostic.probes import (
    effective_capabilities,
    probe_isolation,
    root_writable,
)
from oaf_box.diagnostic.script import (
    BrokeredCall,
    DiagnosticInput,
    EmitLog,
    EmitOutput,
    EmitProgress,
    Fail,
    Hang,
    LlmCall,
    ProbeIsolation,
    SaveArtifact,
    ScriptInvalid,
    SideEffect,
    Sleep,
    StartChild,
    Succeed,
    WaitForApproval,
    parse_script,
)

__all__ = [
    "DIAGNOSTIC_DEFINITION",
    "ENGINE",
    "ENGINE_VERSION",
    "DiagnosticRunner",
    "main",
    "resume_point",
    "WORKFLOW_KINDS",
    "run_by_kind",
    "run_diagnostic",
    "self_test",
]

ENGINE = "diagnostic"
ENGINE_VERSION = "1"
DIAGNOSTIC_DEFINITION = {"kind": "diagnostic", "id": "diagnostic", "version": 1}

# Kernel catalogue codes (``engine.*``), so the run view has an en and an es text for each.
CODE_SCRIPT_INVALID = "engine.setting_unsupported"
CODE_ASKED_TO_FAIL = "engine.gave_up"
CODE_PROVIDER_ERROR = "engine.llm_error"

_DONE = re.compile(r"diag:([0-9]{1,3}):done")
_STARTED = re.compile(r"diag:([0-9]{1,3}):started")
_THEN = re.compile(r"diag:([0-9]{1,3}):then")

# Waiting for a person or a child: poll, doubling from 1 s to at most 15 s. A box M9 stops while
# its run waits is ended by SIGTERM, which cancels the poll.
_POLL_FIRST_S = 1.0
_POLL_MAX_S = 15.0
# A side effect follows the ledger's answers; this many rounds is past every path the ledger has
# (proceed, unknown, reconcile, approval, proceed again).
_LEDGER_ROUNDS = 8

SleepFn = Callable[[float], Awaitable[None]]


def _marker(event: dict[str, Any], pattern: re.Pattern[str]) -> int | None:
    if event.get("type") != "run.progress.reported":
        return None
    message = (event.get("payload") or {}).get("message")
    match = pattern.fullmatch(message) if isinstance(message, str) else None
    return int(match.group(1)) if match else None


def resume_point(events: Sequence[dict[str, Any]]) -> int:
    """The index of the first action not reported done: one past the highest ``diag:<n>:done``."""
    done = [n for n in (_marker(e, _DONE) for e in events) if n is not None]
    return max(done) + 1 if done else 0


def _approval_made_for(events: Sequence[dict[str, Any]], n: int) -> str | None:
    """The ``workflow_approval`` action ``n`` created before this box started, if it did."""
    started_seq: int | None = None
    for event in events:
        if _marker(event, _STARTED) == n:
            started_seq = int(event.get("seq", 0))
    if started_seq is None:
        return None
    for event in events:
        payload = event.get("payload") or {}
        if (
            int(event.get("seq", 0)) > started_seq
            and event.get("type") == "run.pending_action.created"
            and payload.get("kind") == "workflow_approval"
            and isinstance(payload.get("pending_action_id"), str)
        ):
            return str(payload["pending_action_id"])
    return None


#: The model a pseudo-tool's effect names. The diag-sink sits behind the run's **provider** route,
#: and the broker reads every POST on a provider route as a model call that must name its model at
#: the top of the body, refusing one that names none (``broker.model_not_pinned``, oaf-runner#64)
#: before it is forwarded. The diagnostic run's limits admit any model, so naming this one is what
#: lets the effect through; it costs one of the run's diagnostic steps, as any model call does. The
#: sink ignores the field (OpenAgenticFramework#516).
DIAG_EFFECT_MODEL = "diag-effect"


class DiagnosticRunner:
    """One box's pass over the script."""

    def __init__(
        self,
        client: BoxClient,
        script: DiagnosticInput,
        events: Sequence[dict[str, Any]],
        *,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        self.client = client
        self.script = script
        self.history = events
        self.sleep = sleep

    def emit(self, type_: str, **payload: Any) -> None:
        self.client.events.emit(type_, {k: v for k, v in payload.items() if v is not None})

    async def run(self) -> None:
        if not any(e.get("type") == "run.engine.started" for e in self.history):
            self.emit("run.engine.started", engine=ENGINE, engine_version=ENGINE_VERSION)
        start = resume_point(self.history)
        for n in range(start, len(self.script.actions)):
            if await self.step(n, self.script.actions[n]):
                return
            self.emit("run.progress.reported", message=f"diag:{n}:done")
        # A script that ends without ``succeed`` or ``fail`` succeeds: every action it asked for
        # was done.
        self.emit("run.engine.finished", usage="unknown")

    async def step(self, n: int, action: Any) -> bool:
        """Run action ``n``; True when it ended the run (``succeed``, ``fail``, provider error)."""
        match action:
            case EmitLog():
                self.emit("run.log.appended", line=action.line)
            case EmitProgress():
                self.emit("run.progress.reported", message=action.message, percent=action.percent)
            case EmitOutput():
                self.emit(
                    "run.output.produced", answer=action.answer, data=action.data, file_ids=[]
                )
            case Sleep():
                await self.sleep(action.seconds)
            case WaitForApproval():
                await self.wait_for_approval(n, action)
            case SideEffect():
                await self.side_effect(n, action)
            case BrokeredCall():
                return await self.brokered_call(action)
            case LlmCall():
                return await self.llm_call(action)
            case SaveArtifact():
                file_id = await self.client.save_file(
                    action.name, action.content_type, action.content.encode("utf-8")
                )
                self.emit("run.output.produced", file_ids=[file_id])
            case StartChild():
                await self.start_child(n, action)
            case ProbeIsolation():
                problems = await probe_isolation(
                    action.targets, broker_url=self.client.tokens.broker_url
                )
                codes = [p.code for p in problems]
                self.emit(
                    "run.log.appended",
                    line="probe_isolation: " + (", ".join(codes) if codes else "ok"),
                )
                self.emit("run.output.produced", data={"isolation_problems": codes}, file_ids=[])
            case Hang():
                await asyncio.Event().wait()
            case Fail():
                self.emit("run.engine.failed", code=CODE_ASKED_TO_FAIL, message=action.message)
                return True
            case Succeed():
                self.emit("run.engine.finished", usage="unknown")
                return True
            case _:  # Crash: everything reported so far is delivered first, then the box exits
                await self.client.events.flush()
                raise DeliberateCrash()
        return False

    # ------------------------------------------------------------------ waits

    async def _poll(self, check: Callable[[], Awaitable[bool]]) -> None:
        delay = _POLL_FIRST_S
        while not await check():
            await self.sleep(delay)
            delay = min(delay * 2, _POLL_MAX_S)

    async def await_person(self, action_id: str) -> str:
        """Wait until the pending action is answered; its final status."""
        await self.client.events.flush()
        status = "open"

        async def answered() -> bool:
            nonlocal status
            status = str((await self.client.get_pending_action(action_id)).get("status"))
            return status != "open"

        await self._poll(answered)
        self.client.waiting = False
        return status

    async def wait_for_approval(self, n: int, action: WaitForApproval) -> None:
        action_id = _approval_made_for(self.history, n)
        if action_id is None:
            self.emit("run.progress.reported", message=f"diag:{n}:started")
            await self.client.events.flush()
            deadline = (
                datetime.now(UTC) + timedelta(seconds=action.deadline_s)
                if action.deadline_s is not None
                else None
            )
            created = await self.client.create_pending_action(
                PendingActionCreate(
                    kind="workflow_approval",
                    run_id=self.client.run_id,
                    step_id=f"diag:{n}",
                    subject=action.subject,
                    description=action.description,
                    deadline=deadline,
                    deadline_outcome=action.deadline_outcome if deadline is not None else None,
                )
            )
            action_id = str(created["id"])
            # M9 answered that it created the run's own approval: the run waits from here.
            self.client.waiting = True
        status = await self.await_person(action_id)
        self.emit("run.log.appended", line=f"approval {status}")

    async def start_child(self, n: int, action: StartChild) -> None:
        child_input: dict[str, Any] = {
            "actions": [a.model_dump(mode="json", exclude_none=True) for a in action.actions]
        }
        if action.max_attempts is not None:
            child_input["max_attempts"] = action.max_attempts
        child = await self.client.start_child(
            DIAGNOSTIC_DEFINITION,
            child_input,
            awaited=action.awaited,
            idempotency_key=f"diag-child-{self.client.run_id}-{n}",
        )
        self.emit("run.log.appended", line=f"child started: {child['id']}")
        if not action.awaited:
            return
        # M9 answered with an awaited child, so the parent waits for it from here.
        self.client.waiting = child.get("awaited") is True
        await self.client.events.flush()

        async def resumed() -> bool:
            return str((await self.client.get_run()).get("status")) != "waiting"

        await self._poll(resumed)
        self.client.waiting = False

    # ------------------------------------------------------------------ the broker

    async def brokered_call(self, action: BrokeredCall) -> bool:
        try:
            response = await self.client.broker(action.method, action.path, body=action.body)
        except (Unreachable, NoBrokerRoute):
            self.emit(
                "run.log.appended", line=f"brokered_call {action.method} {action.path}: no answer"
            )
            self.emit(
                "run.engine.failed", code=CODE_PROVIDER_ERROR, message="the broker did not answer"
            )
            return True
        line = f"brokered_call {action.method} {action.path}: HTTP {response.status_code}"
        self.emit("run.log.appended", line=line)
        if response.status_code >= 400:
            self.emit(
                "run.engine.failed",
                code=CODE_PROVIDER_ERROR,
                message=f"the broker answered HTTP {response.status_code}",
            )
            return True
        return False

    async def llm_call(self, action: LlmCall) -> bool:
        began = time.monotonic()
        try:
            response = await self.client.broker(
                "POST",
                "/chat/completions",
                body={
                    "model": action.model,
                    "messages": [{"role": "user", "content": action.prompt}],
                    "max_tokens": action.max_tokens,
                },
            )
        except (Unreachable, NoBrokerRoute):
            self.emit(
                "run.engine.failed", code=CODE_PROVIDER_ERROR, message="the broker did not answer"
            )
            return True
        latency_ms = int((time.monotonic() - began) * 1000)
        if response.status_code >= 400:
            self.emit(
                "run.engine.failed",
                code=CODE_PROVIDER_ERROR,
                message=f"the provider answered HTTP {response.status_code}",
            )
            return True
        try:
            usage = response.json().get("usage")
        except (ValueError, AttributeError):
            usage = None
        self.emit(
            "run.llm_call.completed",
            provider=self.script.provider_id or "unknown",
            requested_model=action.model,
            latency_ms=latency_ms,
            usage=usage if isinstance(usage, dict) else None,
        )
        return False

    # ------------------------------------------------------------------ ledgered side effects

    async def _effect(self, tool: str, key: str, args: dict[str, Any]) -> tuple[bool, Any]:
        """The pseudo-tool's call to the diag-sink: (answered, result). ``Unreachable`` when the
        outcome is unknown (the request may or may not have arrived)."""
        headers: dict[str, str] = {}
        if tool == "diag.effect.keyed":
            headers["Idempotency-Key"] = key  # the ledger's key: the sink applies a key once
        elif tool == "diag.effect.reconcile":
            headers["X-Diag-Effect-Ref"] = key  # not deduplicated; the reconcile looks it up
        response = await self.client.broker(
            "POST",
            "/diag/effects",
            body={"model": DIAG_EFFECT_MODEL, "tool": tool, "args": args},
            headers=headers,
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code >= 500:
            raise Unreachable(response.status_code, "the diag-sink failed")
        return response.status_code < 400, body if body is not None else {
            "status": response.status_code
        }

    async def _reconcile(self, key: str) -> Any:
        """``diag.effect.reconcile``'s lookup: the effect's record, or ``None`` when it never
        happened."""
        response = await self.client.broker("GET", f"/diag/effects/{key}")
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise Unreachable(response.status_code, "the reconcile lookup failed")
        try:
            found = response.json()
        except ValueError:
            raise Unreachable(response.status_code, "the reconcile lookup failed") from None
        return found if found is not None else {"exists": True}

    async def side_effect(self, n: int, action: SideEffect) -> None:
        tool = ToolPin(
            package=None,
            package_version=None,
            tool_id=action.tool,
            schema_version=1,
            identity_digest=None,
        )
        args = {"n": n, **action.args}
        digest = args_digest(args)
        # A deliberate failure (``then``) happens once per action: it is marked before it is
        # acted on, so the box that resumes the action makes the call and records it normally.
        then = action.then
        if any(_marker(e, _THEN) == n for e in self.history):
            then = None
        started = False
        for _ in range(_LEDGER_ROUNDS):
            decision = await self.client.begin_operation(
                f"diag:{n}",
                0,
                tool,
                digest,
                ProposedCall(schema_version=tool.schema_version, input=dict(args)),
            )
            key = decision.key
            if not started:
                self.emit(
                    "run.tool_call.started",
                    tool_id=action.tool,
                    schema_version=1,
                    input=args,
                    untrusted=False,
                    ledger_key=key,
                )
                started = True
            if decision.action == "return_result":
                result = decision.entry.result if decision.entry is not None else None
                return self._completed(action.tool, key, output=result)
            if decision.action == "refused_stale":
                raise self.client._stop(StaleFencing())
            if decision.action == "rejected":
                return self._completed(action.tool, key, error={"code": "rejected"})
            if decision.action == "await_approval":
                if decision.pending_action_id is None:
                    raise Unreachable(200, "await_approval named no pending action")
                # M9's answer created the approval and put the run in waiting.
                self.client.waiting = True
                await self.await_person(decision.pending_action_id)
                continue
            if decision.action == "reconcile":
                if action.tool == "diag.effect.keyed":
                    # A keyed call is safe to send again under its key: the sink applies it once.
                    ok, result = await self._effect(action.tool, key, args)
                    found = result if ok else None
                else:
                    found = await self._reconcile(key)
                await self.client.complete_operation(
                    key, OperationOutcome(state="reconciled", result=found)
                )
                if found is not None:
                    return self._completed(action.tool, key, output=found)
                continue  # not found: the entry is intended again and the call happens once
            # proceed
            try:
                ok, result = await self._effect(action.tool, key, args)
            except Unreachable:
                await self.client.complete_operation(
                    key, OperationOutcome(state="outcome_unknown", error={"code": "no_answer"})
                )
                continue
            if then is not None:
                self.emit("run.progress.reported", message=f"diag:{n}:then")
                await self.client.events.flush()
            if then == "crash_after_call":
                raise DeliberateCrash()
            if then == "time_out_after_call":
                then = None
                await self.client.complete_operation(
                    key, OperationOutcome(state="outcome_unknown", error={"code": "timeout"})
                )
                continue
            if not ok:
                await self.client.complete_operation(
                    key, OperationOutcome(state="failed", error={"code": "effect_refused"})
                )
                return self._completed(action.tool, key, error={"code": "effect_refused"})
            await self.client.complete_operation(
                key, OperationOutcome(state="succeeded", result=result)
            )
            return self._completed(action.tool, key, output=result)
        raise Unreachable(200, "the ledger did not settle the call")

    def _completed(
        self, tool: str, key: str, *, output: Any = None, error: dict[str, Any] | None = None
    ) -> None:
        self.emit(
            "run.tool_call.completed",
            tool_id=tool,
            schema_version=1,
            output=output,
            error=error,
            untrusted=False,
            ledger_key=key,
        )


async def run_diagnostic(client: BoxClient, *, sleep: SleepFn = asyncio.sleep) -> None:
    """The diagnostic image's entry: read the script, resume, run it."""
    run = await client.get_run()
    try:
        script = parse_script(run.get("input"))
    except ScriptInvalid as invalid:
        # Refused before any action's event: one failure, naming where, and nothing else.
        client.events.emit(
            "run.engine.failed", {"code": CODE_SCRIPT_INVALID, "message": str(invalid)}
        )
        return
    history = await client.read_own_events()
    await DiagnosticRunner(client, script, history, sleep=sleep).run()


#: Runs whose definition is one of these kinds are workflow boxes: the step executor runs them.
WORKFLOW_KINDS = frozenset({"workflow", "quick_agent"})


async def run_by_kind(client: BoxClient) -> None:
    """The box agent's work: the step executor for a workflow run (P4-4b), the diagnostic script
    otherwise."""
    run = await client.get_run()
    definition = run.get("definition")
    if isinstance(definition, dict) and definition.get("kind") in WORKFLOW_KINDS:
        from oaf_box.executor import run_workflow

        await run_workflow(client)
        return
    await run_diagnostic(client)


def self_test(
    *,
    writable_root: Callable[[], bool] = root_writable,
    uid: Callable[[], int] = os.geteuid,
    capabilities: Callable[[], int] = effective_capabilities,
) -> int:
    """``docker run --rm --read-only <image> --self-test`` prints ``ok``: the package imports, a
    script of every kind parses, and the box is unprivileged on a read-only root."""
    sample: dict[str, Any] = {
        "actions": [
            {"kind": "emit_log"},
            {"kind": "emit_progress"},
            {"kind": "emit_output", "answer": "ok"},
            {"kind": "sleep", "seconds": 0},
            {"kind": "wait_for_approval"},
            {"kind": "side_effect", "tool": "diag.effect.keyed"},
            {"kind": "brokered_call"},
            {"kind": "llm_call", "model": "diag"},
            {"kind": "save_artifact"},
            {"kind": "start_child", "actions": [{"kind": "succeed"}]},
            {"kind": "probe_isolation"},
            {"kind": "crash"},
            {"kind": "hang"},
            {"kind": "fail"},
            {"kind": "succeed"},
        ]
    }
    try:
        parse_script(sample)
    except ScriptInvalid as invalid:
        print(f"oaf-box: {invalid}", file=sys.stderr)
        return EXIT_SOFTWARE
    if uid() == 0:
        print("oaf-box: the diagnostic box runs as root", file=sys.stderr)
        return EXIT_SOFTWARE
    if capabilities() != 0:
        print("oaf-box: the diagnostic box holds a capability", file=sys.stderr)
        return EXIT_SOFTWARE
    if writable_root():
        print("oaf-box: the diagnostic box's root filesystem is writable", file=sys.stderr)
        return EXIT_SOFTWARE
    print("ok")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """``oaf-box-diagnostic``: the diagnostic image's entry point."""
    parser = argparse.ArgumentParser(prog="oaf-box-diagnostic")
    parser.add_argument("--self-test", action="store_true", help="check the image and print ok")
    options = parser.parse_args(argv)
    if options.self_test:
        return self_test()
    return asyncio.run(run_box(run_by_kind))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
