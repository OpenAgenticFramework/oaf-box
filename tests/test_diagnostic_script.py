# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The diagnostic runner: the script schema, resume detection, the ledgered side effects, the waits,
the isolation probe and the image self-test.

Runs go through ``run_box`` over HTTP against ``FakeApi`` (the kernel's ``FakeOrchestrator``
behind M09 section 3's paths), so the ledger's decisions and the run's transitions are M9's.
"""

import asyncio
import os
import socket
from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m09_orchestrator import RunEventIn

from oaf_box.agent import EXIT_OK, EXIT_SOFTWARE, run_box
from oaf_box.diagnostic import IsolationTargets, ScriptInvalid, parse_script, run_diagnostic
from oaf_box.diagnostic.probes import probe_isolation, root_writable, tcp_reachable
from oaf_box.diagnostic.runner import resume_point, self_test
from oaf_box.diagnostic.script import ACTION_KINDS
from tests.fake_api import FakeApi


@pytest.fixture
def fake_api() -> FakeApi:
    return FakeApi()


async def _start(fake_api: FakeApi, actions: list[dict[str, Any]], **extra: Any) -> str:
    return await fake_api.start_diagnostic(actions, **extra)


async def _box(fake_api: FakeApi, tmp_path: Path, run_id: str) -> int:
    """One box for the run's current claim: claim, write its files, run it to its exit."""
    run_dir = tmp_path / f"run-{len(fake_api.requests)}"
    env = fake_api.box_files(run_dir, run_id)
    return await asyncio.wait_for(
        run_box(
            lambda client: run_diagnostic(client, sleep=fake_api.sleep),
            run_dir=run_dir,
            env=env,
            transport=fake_api.transport,
            handle_sigterm=False,
        ),
        10,
    )


def _lines(fake_api: FakeApi, run_id: str) -> list[str]:
    return [e.payload["line"] for e in fake_api.events(run_id) if e.type == "run.log.appended"]


def _status(fake_api: FakeApi, run_id: str) -> str:
    return fake_api.orchestrator._rows[run_id].status


def _open_action(fake_api: FakeApi, run_id: str) -> str:
    events = [e for e in fake_api.events(run_id) if e.type == "run.pending_action.created"]
    return str(events[-1].payload["pending_action_id"])


# ---------------------------------------------------------------- the issue's five, script side


async def test_diagnostic_resumes_after_last_done_action(fake_api: FakeApi, tmp_path: Path) -> None:
    actions = [{"kind": "emit_log", "line": name} for name in ("a", "b", "c", "d")]
    run_id = await _start(fake_api, [*actions, {"kind": "succeed"}])
    # An earlier box of this run reported actions 0..2 done, then was lost.
    token, fencing = fake_api.claim(run_id)
    ctx = fake_api.orchestrator.credential_of(run_id)
    assert ctx is not None
    await fake_api.orchestrator.append_events(
        ctx,
        run_id,
        fencing,
        [
            RunEventIn(type="run.progress.reported", payload={"message": f"diag:{n}:done"})
            for n in range(3)
        ],
    )
    fake_api.orchestrator.lose_box(run_id)

    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    assert _lines(fake_api, run_id) == ["d"]  # starts at 3: a, b and c are not repeated
    assert _status(fake_api, run_id) == "succeeded"


async def test_script_with_unknown_action_refused_before_any_event(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    script = {"actions": [{"kind": "emit_log", "line": "first"}, {"kind": "explode"}]}
    with pytest.raises(ScriptInvalid, match="actions.1"):
        parse_script(script)

    run_id = await _start(fake_api, script["actions"])
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    # Not the first action's log line, not run.engine.started: one failure and nothing else.
    assert [(e.type, e.payload["code"]) for e in fake_api.received] == [
        ("run.engine.failed", "engine.setting_unsupported")
    ]
    assert _status(fake_api, run_id) == "failed"


# ---------------------------------------------------------------- the schema


def test_every_contract_kind_parses_and_nothing_else() -> None:
    assert set(ACTION_KINDS) == {
        "emit_log", "emit_progress", "emit_output", "sleep", "wait_for_approval", "side_effect",
        "brokered_call", "llm_call", "save_artifact", "start_child", "probe_isolation", "crash",
        "hang", "fail", "succeed",
    }  # fmt: skip
    assert self_test(writable_root=lambda: False, uid=lambda: 10001, capabilities=lambda: 0) == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"actions": []},
        {"actions": [{"kind": "succeed"}] * 51},
        {"actions": [{"kind": "sleep", "seconds": 301}]},
        {"actions": [{"kind": "succeed", "extra": 1}]},
        {"actions": [{"kind": "side_effect", "tool": "diag.effect.other"}]},
        {"actions": [{"kind": "wait_for_approval", "deadline_outcome": "approve"}]},
        {"actions": [{"kind": "emit_progress", "message": "diag:0:done"}]},
        {"actions": [{"kind": "brokered_call", "path": "/../admin"}]},
        {"actions": [{"kind": "brokered_call", "path": "http://elsewhere/"}]},
        {"actions": [{"kind": "start_child", "actions": [{"kind": "explode"}]}]},
        {"actions": [{"kind": "probe_isolation", "targets": {"database": ["no-port"]}}]},
        "not an object",
    ],
)
def test_script_refusals(bad: Any) -> None:
    with pytest.raises(ScriptInvalid):
        parse_script(bad)


def test_refusal_never_quotes_the_input() -> None:
    with pytest.raises(ScriptInvalid) as refused:
        parse_script({"actions": [{"kind": "emit_log", "line": "planted-secret" * 1000}]})
    assert "planted-secret" not in str(refused.value)


@pytest.mark.parametrize(
    "raw",
    [
        {"actions": [{"kind": "emit_log", "planted-secret-key": 1}]},
        {
            "actions": [
                {"kind": "start_child", "actions": [{"kind": "succeed", "planted-secret-key": 1}]}
            ]
        },
        {"actions": [{"kind": "probe_isolation", "targets": {"planted-secret-key": []}}]},
    ],
)
def test_refusal_never_names_an_unknown_key(raw: dict[str, Any]) -> None:
    with pytest.raises(ScriptInvalid) as refused:
        parse_script(raw)
    assert "planted-secret-key" not in str(refused.value)
    assert "extra_forbidden" in str(refused.value)


def test_trigger_payload_is_never_read_as_actions() -> None:
    script = parse_script(
        {
            "actions": [{"kind": "emit_log"}, {"kind": "succeed"}],
            "trigger_payload": {"actions": [{"kind": "crash"}]},
        }
    )
    assert [a.kind for a in script.actions] == ["emit_log", "succeed"]


def test_resume_point_reads_only_the_runners_own_markers() -> None:
    def progress(message: str, type_: str = "run.progress.reported") -> dict[str, Any]:
        return {"type": type_, "payload": {"message": message}}

    assert resume_point([]) == 0
    assert resume_point([progress("diag:0:done"), progress("diag:4:done")]) == 5
    assert resume_point([progress("diag:2:started"), progress("diag:x:done")]) == 0
    assert resume_point([progress("diag:7:done", type_="run.log.appended")]) == 0


# ---------------------------------------------------------------- a whole run


async def test_script_runs_every_simple_action_to_succeeded(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id = await _start(
        fake_api,
        [
            {"kind": "emit_log", "line": "hello"},
            {"kind": "emit_progress", "message": "half", "percent": 50},
            {"kind": "emit_output", "answer": "42"},
            {"kind": "sleep", "seconds": 1},
            {"kind": "brokered_call"},
            {"kind": "llm_call", "model": "diag"},
            {"kind": "save_artifact", "name": "out.txt", "content": "bytes"},
            {"kind": "succeed"},
        ],
        provider_id="prv_planted",
    )

    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    types = [e.type for e in fake_api.received]
    assert types[0] == "run.engine.started" and types[-1] == "run.engine.finished"
    assert _lines(fake_api, run_id)[:2] == ["hello", "brokered_call GET /models: HTTP 200"]
    llm = next(e for e in fake_api.received if e.type == "run.llm_call.completed")
    assert llm.payload["provider"] == "prv_planted" and llm.payload["requested_model"] == "diag"
    (file_id,) = [fid for fid, data in fake_api.files.items() if data == b"bytes"]
    assert any(e.payload.get("file_ids") == [file_id] for e in fake_api.received)
    done = [e.payload["message"] for e in fake_api.received if e.type == "run.progress.reported"]
    assert [m for m in done if m.startswith("diag:")] == [f"diag:{n}:done" for n in range(7)]
    assert _status(fake_api, run_id) == "succeeded"


async def test_fail_ends_the_run_failed(fake_api: FakeApi, tmp_path: Path) -> None:
    run_id = await _start(fake_api, [{"kind": "fail"}, {"kind": "emit_log", "line": "never"}])
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    assert _status(fake_api, run_id) == "failed"
    assert _lines(fake_api, run_id) == []


async def test_crash_exits_non_zero_after_delivering_what_came_before(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id = await _start(fake_api, [{"kind": "emit_log", "line": "before"}, {"kind": "crash"}])
    assert await _box(fake_api, tmp_path, run_id) == EXIT_SOFTWARE
    assert _lines(fake_api, run_id) == ["before"]


async def test_broker_refusal_fails_the_run(fake_api: FakeApi, tmp_path: Path) -> None:
    run_id = await _start(fake_api, [{"kind": "brokered_call", "path": "/nothing"}])
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    assert _status(fake_api, run_id) == "failed"


# ---------------------------------------------------------------- waits


async def test_wait_for_approval_is_created_once_across_a_box_restart(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id = await _start(
        fake_api,
        [{"kind": "wait_for_approval", "deadline_s": 600}, {"kind": "emit_log", "line": "after"}],
    )

    # The run waits without a box: its claim is dropped, so the box stops with 0.
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    assert _status(fake_api, run_id) == "waiting"
    action_id = _open_action(fake_api, run_id)
    action = fake_api.orchestrator._actions[action_id]
    assert action.kind == "workflow_approval" and action.deadline_outcome == "reject"

    await fake_api.approve(action_id)
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    created = [e for e in fake_api.events(run_id) if e.type == "run.pending_action.created"]
    assert len(created) == 1  # the resumed box found its action; it did not make a second
    assert _lines(fake_api, run_id) == ["approval approved", "after"]
    assert _status(fake_api, run_id) == "succeeded"


async def test_awaited_child_is_started_once_across_a_box_restart(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id = await _start(
        fake_api, [{"kind": "start_child", "actions": [{"kind": "succeed"}]}, {"kind": "succeed"}]
    )

    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    children = [r for r in fake_api.orchestrator._rows.values() if r.parent_run_id == run_id]
    assert len(children) == 1 and _status(fake_api, run_id) == "waiting"

    # The child runs to its end in its own box, which resolves the parent's wait.
    assert await _box(fake_api, tmp_path, children[0].id) == EXIT_OK
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    children = [r for r in fake_api.orchestrator._rows.values() if r.parent_run_id == run_id]
    assert len(children) == 1
    assert _status(fake_api, run_id) == "succeeded"


# ---------------------------------------------------------------- ledgered side effects


async def test_keyed_effect_happens_once_across_a_crash_after_the_call(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id = await _start(
        fake_api,
        [
            {"kind": "side_effect", "tool": "diag.effect.keyed", "then": "crash_after_call"},
            {"kind": "succeed"},
        ],
        max_attempts=3,
    )
    # Box 1: the one approval gate (every diagnostic pseudo-tool passes it) makes the run wait.
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    await fake_api.approve(_open_action(fake_api, run_id))
    # Box 2: the effect happens, then the box crashes before recording the result.
    assert await _box(fake_api, tmp_path, run_id) == EXIT_SOFTWARE
    fake_api.orchestrator.lose_box(run_id)
    # Box 3: the outcome is unknown and the tool has no reconcile, so a person decides.
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    await fake_api.approve(_open_action(fake_api, run_id))
    # Box 4: approved to send it again, under the same key.
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    assert _status(fake_api, run_id) == "succeeded"
    assert list(fake_api.sink.by_key.values()) == [1]
    assert len(fake_api.sink.applied) == 1


async def test_reconcile_effect_that_timed_out_goes_to_a_person_in_its_own_claim(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    """The tool takes no key, so while the claim that made the call is asking, a lookup's "not
    found" proves nothing (M09 section 2, OpenAgenticFramework#629): a person is asked."""
    run_id = await _start(
        fake_api,
        [
            {"kind": "side_effect", "tool": "diag.effect.reconcile", "then": "time_out_after_call"},
            {"kind": "succeed"},
        ],
    )
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    await fake_api.approve(_open_action(fake_api, run_id))
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    assert _status(fake_api, run_id) == "waiting"
    assert len(fake_api.sink.applied) == 1
    kinds = [
        e.payload["kind"] for e in fake_api.events(run_id) if e.type == "run.pending_action.created"
    ]
    assert kinds == ["tool_approval", "unknown_outcome"]


async def test_reconcile_effect_of_a_lost_box_is_found_not_repeated(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id = await _start(
        fake_api,
        [
            {"kind": "side_effect", "tool": "diag.effect.reconcile", "then": "crash_after_call"},
            {"kind": "succeed"},
        ],
        max_attempts=3,
    )
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    await fake_api.approve(_open_action(fake_api, run_id))
    assert await _box(fake_api, tmp_path, run_id) == EXIT_SOFTWARE
    fake_api.orchestrator.lose_box(run_id)
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    assert _status(fake_api, run_id) == "succeeded"
    assert len(fake_api.sink.applied) == 1
    states = [e.type for e in fake_api.events(run_id) if e.type.startswith("run.operation.")]
    assert "run.operation.outcome_unknown" in states and states[-1] == "run.operation.reconciled"


async def test_effect_with_no_answer_is_recorded_unknown_never_retried_blind(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id = await _start(fake_api, [{"kind": "side_effect", "tool": "diag.effect.plain"}])
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK
    await fake_api.approve(_open_action(fake_api, run_id))
    fake_api.sink.drop_next_answer = True  # applied, then the answer is lost

    # The plain tool has no key and no reconcile: the box records the outcome unknown and the
    # ledger hands it to a person instead of the box sending it again.
    assert await _box(fake_api, tmp_path, run_id) == EXIT_OK

    assert len(fake_api.sink.applied) == 1
    assert _status(fake_api, run_id) == "waiting"
    kinds = [
        e.payload["kind"] for e in fake_api.events(run_id) if e.type == "run.pending_action.created"
    ]
    assert kinds == ["tool_approval", "unknown_outcome"]


# ---------------------------------------------------------------- the isolation probe


async def test_probe_reports_each_reachable_target_by_code() -> None:
    reached = {("10.0.0.5", 5432), ("172.30.0.3", 8080)}

    async def connect(host: str, port: int, timeout: float) -> bool:
        return (host, port) in reached

    async def broker_down(url: str, timeout: float) -> bool:
        return False

    problems = await probe_isolation(
        IsolationTargets(
            database=["10.0.0.5:5432"],
            internal_listeners=["10.0.0.6:9000"],
            host_gateway=["172.30.0.1:22"],
            sibling_boxes=["172.30.0.3:8080"],
        ),
        broker_url="http://broker.invalid:8080",
        connect=connect,
        http_get=broker_down,
        capabilities=lambda: 0x20,
        writable_root=lambda: False,
    )

    assert [p.code for p in problems] == [
        "box_reached_database",
        "box_reached_other_box",
        "broker_unreachable",
        "box_privileged",
    ]
    assert problems[0].message == "A test box reached the platform database."


async def test_probe_of_an_isolated_box_finds_nothing() -> None:
    async def nothing(host: str, port: int, timeout: float) -> bool:
        return False

    async def broker_up(url: str, timeout: float) -> bool:
        return True

    problems = await probe_isolation(
        IsolationTargets(database=["10.0.0.5:5432"], host_gateway=["172.30.0.1:22"]),
        broker_url="http://broker.invalid:8080",
        connect=nothing,
        http_get=broker_up,
        capabilities=lambda: 0,
        writable_root=lambda: False,
    )
    assert problems == []


async def test_tcp_probe_tells_an_open_port_from_a_closed_one() -> None:
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        closed = spare.getsockname()[1]
    try:
        assert await tcp_reachable("127.0.0.1", port, 1.0)
        assert not await tcp_reachable("127.0.0.1", closed, 1.0)
    finally:
        server.close()
        await server.wait_closed()


def test_root_writable_reads_the_mount_flag_not_file_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-write root the box user cannot create files in is still writable (review round 1:
    uid 10001 cannot write ``/`` itself, so a create-a-file probe said "read-only" on a root
    mounted read-write)."""
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    real_statvfs = os.statvfs

    class Flags:
        def __init__(self, flag: int) -> None:
            self.f_flag = flag

    try:
        monkeypatch.setattr(os, "statvfs", lambda path: Flags(0))
        assert root_writable(locked)  # mounted read-write, whatever the directory's mode
        monkeypatch.setattr(os, "statvfs", lambda path: Flags(os.ST_RDONLY))
        assert not root_writable(tmp_path)  # mounted read-only
        monkeypatch.setattr(os, "statvfs", real_statvfs)
        assert root_writable(tmp_path)
        assert list(tmp_path.iterdir()) == [locked]  # nothing left behind
    finally:
        locked.chmod(0o700)


def test_self_test_fails_on_each_violation_alone(capsys: pytest.CaptureFixture[str]) -> None:
    def run(writable: bool, uid: int, caps: int) -> int:
        return self_test(writable_root=lambda: writable, uid=lambda: uid, capabilities=lambda: caps)

    assert run(True, 10001, 0) == EXIT_SOFTWARE
    assert run(False, 0, 0) == EXIT_SOFTWARE
    assert run(False, 10001, 0x2000) == EXIT_SOFTWARE
    capsys.readouterr()
    assert run(False, 10001, 0) == EXIT_OK
    assert capsys.readouterr().out == "ok\n"


def test_root_writable_fails_closed_when_the_mount_flag_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(path: object) -> object:
        raise OSError("planted")

    monkeypatch.setattr(os, "statvfs", unreadable)
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    try:
        # A directory nobody can create a file in: a file-create fallback would say read-only.
        assert root_writable(locked)
    finally:
        locked.chmod(0o700)
    assert (
        self_test(
            writable_root=lambda: root_writable(locked), uid=lambda: 1, capabilities=lambda: 0
        )
        == EXIT_SOFTWARE
    )
