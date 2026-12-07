# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Tool nodes: every write through M9's ledger, reads marked untrusted, failures per item."""

import asyncio

import pytest
from oaf_kernel.contracts.m05_tools import ToolError, ToolResult

from oaf_box.agent.errors import StaleFencing
from tests.executor.conftest import (
    READ,
    WRITE,
    BoxLost,
    Lab,
    StubTools,
    assignment,
    descriptor,
    failing,
)


def _issue_step(items: int = 1) -> object:
    return assignment(
        "tool.call",
        [{"n": i} for i in range(items)],
        [{"args": {"title": f"t{i}"}} for i in range(items)],
        tool=WRITE,
    )


@pytest.mark.parametrize("reconcile", [True, False], ids=["reconcile", "no-reconcile"])
async def test_tool_node_retry_after_lost_box_does_not_repeat_effect(
    lab: Lab, reconcile: bool
) -> None:
    """Review focus 3: the box dies after "create issue" made its call and before it reported.
    The new claim's executor gets the same step again; the ledger key is unchanged, the entry is
    ``outcome_unknown``, and the retry reconciles (or the run waits for a person). The effect
    count stays 1."""
    lab.allow(WRITE, approval_off=True, reconcile=reconcile)
    tools = StubTools((descriptor(WRITE, effect="write_act", reconcile=reconcile),))
    step = _issue_step()
    lab.api.orchestrator.assign_step(lab.run_id, step)  # type: ignore[arg-type]

    tools.crash_after_call = True
    with pytest.raises(BoxLost):
        await lab.executor(lab.box(), tools).run()
    assert len(tools.effects) == 1
    first_key = tools.keys[0]
    assert first_key is not None

    tools.crash_after_call = False
    second = lab.box(reclaim=True)
    await lab.executor(second, tools).run()

    assert len(tools.effects) == 1  # never a second issue
    results = lab.api.orchestrator.step_results(lab.run_id)
    if reconcile:
        assert tools.reconciles == 1
        assert [r.status for r in results] == ["succeeded"]
        assert results[0].outputs["main"] == [{"issue": 1, "title": "t0"}]
        entry = await second.get_operation(first_key)
        assert entry["state"] == "reconciled"
    else:
        # No reconcile: M9 created an unknown_outcome pending action and the run waits.
        assert tools.reconciles == 0
        assert results == []
        assert second.waiting is True
        assert await lab.status() == "waiting"
        assert len(await lab.pending("unknown_outcome")) == 1


async def test_write_act_tool_node_waits_for_approval_by_default(lab: Lab) -> None:
    lab.allow(WRITE, approval_off=False, reconcile=False)
    tools = StubTools((descriptor(WRITE, effect="write_act"),))
    lab.api.orchestrator.assign_step(lab.run_id, _issue_step())  # type: ignore[arg-type]

    first = lab.box()
    await lab.executor(first, tools).run()
    assert tools.effects == []  # nothing happened before a person said yes
    assert first.waiting is True
    assert lab.api.orchestrator.step_results(lab.run_id) == []
    pending = await lab.pending("tool_approval")
    assert len(pending) == 1

    await lab.api.approve(pending[0].id)
    second = lab.box(reclaim=True)
    await lab.executor(second, tools).run()
    assert len(tools.effects) == 1
    assert tools.keys[0] is not None  # the ledger's key reaches a tool that accepts one
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "succeeded"


async def test_a_tool_of_unknown_effect_goes_through_the_ledger(lab: Lab) -> None:
    """A tool the library cannot describe is treated as a write: approval first."""
    lab.allow(WRITE, approval_off=False, reconcile=False)
    tools = StubTools(())
    lab.api.orchestrator.assign_step(lab.run_id, _issue_step())  # type: ignore[arg-type]
    client = lab.box()
    await lab.executor(client, tools).run()
    assert tools.effects == []
    assert client.waiting is True


async def test_a_succeeded_write_is_answered_from_the_ledger_on_a_new_attempt(lab: Lab) -> None:
    """The call succeeded and was recorded, then the box died before reporting the step: the new
    attempt answers the item from the ledger without calling the tool."""
    lab.allow(WRITE, approval_off=True, reconcile=False)
    tools = StubTools((descriptor(WRITE, effect="write_act"),))
    lab.api.orchestrator.assign_step(lab.run_id, _issue_step())  # type: ignore[arg-type]
    first = lab.box()
    loop = lab.executor(first, tools)

    async def lost(step_id: str, result: object) -> None:
        raise BoxLost()

    first.report_step_result = lost  # type: ignore[method-assign]
    with pytest.raises(BoxLost):
        await loop.run()
    assert len(tools.effects) == 1
    await lab.executor(lab.box(reclaim=True), tools).run()
    assert len(tools.effects) == 1
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.outputs["main"] == [{"issue": 1, "title": "t0"}]


async def test_a_failed_item_is_one_item_error_and_the_others_deliver(lab: Lab) -> None:
    lab.allow(WRITE, approval_off=True, reconcile=False)
    tools = StubTools((descriptor(WRITE, effect="write_act"),))
    calls = 0

    def second_fails(call: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            return failing("tool.input_invalid")(call)  # type: ignore[arg-type]
        return ToolResult(output={"ok": calls}, untrusted=False)

    tools.answer = second_fails  # type: ignore[assignment]
    lab.api.orchestrator.assign_step(lab.run_id, _issue_step(3))  # type: ignore[arg-type]
    await lab.executor(lab.box(), tools).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "failed" and result.error is None
    assert result.outputs["main"] == [{"ok": 1}, {"ok": 3}]
    [error] = result.item_errors
    assert (error.code, error.item_index) == ("step.tool_error", 1)
    assert error.details == {"reason": "tool_error", "tool_code": "tool.input_invalid"}
    assert "planted" not in error.message  # the tool's message may hold data; never reported


async def test_a_read_tool_from_outside_marks_the_run_untrusted(lab: Lab) -> None:
    tools = StubTools((descriptor(READ, effect="read", connection_kind="github_token"),))
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment("tool.call", [{"n": 1}], {"args": {"number": 7}}, tool=READ),
    )
    client = lab.box()
    await lab.executor(client, tools).run()
    assert len(tools.effects) == 1
    assert tools.keys == [None]  # a read never touches the ledger
    types = [e.type for e in lab.api.received]
    assert "run.input.marked_untrusted" in types
    marked = next(e for e in lab.api.received if e.type == "run.input.marked_untrusted")
    assert marked.payload["source"] == "tool_result"
    completed = next(e for e in lab.api.received if e.type == "run.tool_call.completed")
    assert completed.payload["untrusted"] is True


async def test_a_read_tool_with_no_connection_or_hosts_is_not_marked(lab: Lab) -> None:
    tools = StubTools((descriptor(READ, effect="read"),))
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment("tool.call", [{"n": 1}], {"args": {"number": 7}}, tool=READ),
    )
    await lab.executor(lab.box(), tools).run()
    types = [e.type for e in lab.api.received]
    assert "run.tool_call.completed" in types
    assert "run.input.marked_untrusted" not in types


async def test_stale_fencing_stops_executor(lab: Lab) -> None:
    """M9 answers ``run_operation.stale_fencing`` (another claim took the run over): the executor
    stops at once, runs nothing, and the client sends nothing more."""
    tools = StubTools((descriptor(READ, effect="read"),))
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("tool.call", [{"n": 1}], {"args": {}}, tool=READ)
    )
    old = lab.box()
    # What a box sees in the window before its revoked credential lands (M9 checks first).
    lab.api.orchestrator.fail_next("get_step_work", "run_operation.stale_fencing")
    before = len(lab.api.requests)
    with pytest.raises(StaleFencing):
        await lab.executor(old, tools).run()
    assert len(lab.api.requests) == before + 1  # one refused call, then nothing
    assert tools.effects == []
    with pytest.raises(StaleFencing):
        await old.get_step_work("again")
    assert len(lab.api.requests) == before + 1


async def test_stale_fencing_on_the_report_stops_without_another_step(lab: Lab) -> None:
    tools = StubTools((descriptor(READ, effect="read"),))
    for _ in range(2):
        lab.api.orchestrator.assign_step(
            lab.run_id, assignment("tool.call", [{"n": 1}], {"args": {}}, tool=READ)
        )
    client = lab.box()
    lab.api.orchestrator.fail_next("report_step_result", "run_operation.stale_fencing")
    with pytest.raises(StaleFencing):
        await lab.executor(client, tools).run()
    assert len(tools.effects) == 1  # the second step was never asked for


@pytest.mark.parametrize(
    ("found", "reason"),
    [("not_done", "not_found_after_unknown"), ("unknown", "outcome_unknown")],
    ids=["not-found-is-reported", "unknown-is-reported"],
)
async def test_after_an_unknown_outcome_the_box_reports_and_never_calls_again(
    lab: Lab, found: str, reason: str
) -> None:
    """Once the entry is ``outcome_unknown`` the box never makes the effect again for that item,
    whatever M9 says next. Not found is recorded (so M9 answers ``proceed`` to whoever asks next)
    and the item fails; unknown fails the item and leaves the entry."""
    lab.allow(WRITE, approval_off=True, reconcile=True)
    tools = StubTools((descriptor(WRITE, effect="write_act", reconcile=True),))
    lab.api.orchestrator.assign_step(lab.run_id, _issue_step())  # type: ignore[arg-type]
    tools.crash_after_call = True
    with pytest.raises(BoxLost):
        await lab.executor(lab.box(), tools).run()
    tools.crash_after_call, tools.found = False, found
    await lab.executor(lab.box(reclaim=True), tools).run()
    assert tools.reconciles == 1
    assert len(tools.effects) == 1
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "failed"
    assert result.item_errors[0].details == {"reason": reason}
    if found == "not_done":
        # Recorded: the entry is intended again, and M9 would now answer proceed.
        [key] = {k for k in tools.keys if k is not None}
        entry = await lab.clients[-1].get_operation(key)
        assert entry["state"] == "intended"


async def test_a_timed_out_write_reconciled_not_found_is_not_called_again(lab: Lab) -> None:
    """In one box: the call times out (``outcome_unknown``), M9 answers ``reconcile``, the
    reconcile finds nothing. M9 would answer ``proceed`` next; the box reports instead."""
    lab.allow(WRITE, approval_off=True, reconcile=True)
    tools = StubTools((descriptor(WRITE, effect="write_act", reconcile=True),), found="not_done")

    async def slow(call: object) -> object:
        tools.effects.append({})
        await asyncio.sleep(5)
        raise AssertionError("not reached")

    tools.execute = slow  # type: ignore[method-assign, assignment]
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment("tool.call", [{"n": 0}], {"args": {"title": "t"}}, tool=WRITE, timeout_s=1),
    )
    await lab.executor(lab.box(), tools).run()
    assert len(tools.effects) == 1
    assert tools.reconciles == 1
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.item_errors[0].details == {"reason": "not_found_after_unknown"}


async def test_a_write_that_times_out_is_recorded_unknown_and_never_called_again(
    lab: Lab,
) -> None:
    """The call may have taken effect: the box records ``outcome_unknown`` and follows M9, which
    asks for a person when the tool has no reconcile. The tool is called exactly once."""
    lab.allow(WRITE, approval_off=True, reconcile=False)
    tools = StubTools((descriptor(WRITE, effect="write_act"),))

    async def slow(call: object) -> object:
        tools.effects.append({})
        await asyncio.sleep(5)
        raise AssertionError("not reached")

    tools.execute = slow  # type: ignore[method-assign, assignment]
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment("tool.call", [{"n": 0}], {"args": {"title": "t"}}, tool=WRITE, timeout_s=1),
    )
    client = lab.box()
    await lab.executor(client, tools).run()
    assert len(tools.effects) == 1
    assert client.waiting is True
    assert len(await lab.pending("unknown_outcome")) == 1
    assert lab.api.orchestrator.step_results(lab.run_id) == []


async def test_a_write_that_returns_an_unknown_outcome_is_recorded_unknown_and_never_called_again(
    lab: Lab,
) -> None:
    """OpenAgenticFramework#629: the runner may return it as a result instead of timing out. Same
    fact, same path: ``outcome_unknown``, a person asked, one call."""
    lab.allow(WRITE, approval_off=True, reconcile=False)
    unknown = ToolResult(
        error=ToolError(code="tool.outcome_unknown"), outcome_unknown=True, untrusted=False
    )
    tools = StubTools((descriptor(WRITE, effect="write_act"),), answer=lambda call: unknown)
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("tool.call", [{"n": 0}], {"args": {"title": "t"}}, tool=WRITE)
    )
    client = lab.box()
    await lab.executor(client, tools).run()
    assert len(tools.effects) == 1
    assert client.waiting is True
    assert len(await lab.pending("unknown_outcome")) == 1
    assert lab.api.orchestrator.step_results(lab.run_id) == []


async def test_a_proceed_after_the_box_recorded_unknown_is_not_followed(lab: Lab) -> None:
    """Defence in depth: should M9 ever answer ``proceed`` for an entry this box recorded
    ``outcome_unknown``, the box still does not call the tool again; it fails the item."""
    from oaf_kernel.contracts.m09_orchestrator import LedgerDecision

    lab.allow(WRITE, approval_off=True, reconcile=True)
    tools = StubTools((descriptor(WRITE, effect="write_act", reconcile=True),))

    async def slow(call: object) -> object:
        tools.effects.append({})
        await asyncio.sleep(5)
        raise AssertionError("not reached")

    tools.execute = slow  # type: ignore[method-assign, assignment]
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment("tool.call", [{"n": 0}], {"args": {"title": "t"}}, tool=WRITE, timeout_s=1),
    )
    client = lab.box()
    real = client.begin_operation
    asked = 0

    async def proceed_again(*args: object) -> LedgerDecision:
        nonlocal asked
        asked += 1
        decision = await real(*args)  # type: ignore[arg-type]
        if asked == 1:
            return decision
        return LedgerDecision(
            key=decision.key, action="proceed", entry=None, pending_action_id=None
        )

    client.begin_operation = proceed_again  # type: ignore[method-assign, assignment]
    await lab.executor(client, tools).run()
    assert len(tools.effects) == 1
    assert asked == 2
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.item_errors[0].details == {"reason": "outcome_unknown"}
