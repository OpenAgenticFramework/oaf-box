# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The executor loop: asking, reporting, lost answers, the box entry, and what it never opens."""

import asyncio
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from oaf_box.agent.errors import EXIT_OK, Unreachable
from oaf_box.agent.main import run_box
from oaf_box.diagnostic.runner import run_by_kind
from oaf_box.executor import ExecutorLoop, box_tool_runner, run_workflow
from tests.executor.conftest import READ, Lab, StubTools, assignment, descriptor
from tests.fake_api import box_env


async def test_the_executor_ends_when_m9_has_no_box_step(lab: Lab) -> None:
    client = lab.box()
    await lab.executor(client, StubTools(())).run()
    steps = [r for r in lab.api.requests if r.url.path.endswith("/step-work")]
    assert len(steps) == 1
    assert lab.api.orchestrator.step_results(lab.run_id) == []


async def test_steps_run_in_order_and_each_is_reported_once(lab: Lab) -> None:
    for n in range(3):
        lab.api.orchestrator.assign_step(
            lab.run_id, assignment("data.set", [{"n": n}], {"fields": {"seen": n}})
        )
    await lab.executor(lab.box(), StubTools(())).run()
    results = lab.api.orchestrator.step_results(lab.run_id)
    assert [r.outputs["main"] for r in results] == [[{"n": n, "seen": n}] for n in range(3)]


async def test_a_lost_step_work_answer_is_asked_again_with_the_same_key(lab: Lab) -> None:
    """M9 recorded the assignment, the answer never arrived: the repeat carries the same
    Idempotency-Key, so the same step comes back and is run once."""
    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", [{"n": 1}], {"fields": {}}))
    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", [{"n": 2}], {"fields": {}}))
    lost = {"done": False}
    real = lab.api._api

    async def lose_first(request: httpx.Request, path: str) -> httpx.Response:
        answer = await real(request, path)
        if path.endswith("/step-work") and not lost["done"]:
            lost["done"] = True
            raise httpx.ReadTimeout("planted lost answer", request=request)
        return answer

    lab.api._api = lose_first  # type: ignore[method-assign]
    keys = iter(["key-a", "key-b", "key-c", "key-d"])
    client = lab.box()
    await ExecutorLoop(client, StubTools(()), sleep=lab.api.sleep, new_key=lambda: next(keys)).run()
    asked = [
        r.headers["idempotency-key"] for r in lab.api.requests if r.url.path.endswith("/step-work")
    ]
    assert asked == ["key-a", "key-a", "key-b", "key-c"]
    results = lab.api.orchestrator.step_results(lab.run_id)
    assert [r.outputs["main"] for r in results] == [[{"n": 1}], [{"n": 2}]]


async def test_a_step_that_does_not_name_its_connection_is_asked_for_again(lab: Lab) -> None:
    """An M9 from before ``connection_id``, not yet replaced by the upgrade: the same key is asked
    again until the answer says which connection, or none, and the step is run once."""
    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", [{"n": 1}], {"fields": {}}))
    lab.api.m9_before_connection_id = 2
    keys = iter(["key-a", "key-b", "key-c"])
    client = lab.box()
    await ExecutorLoop(client, StubTools(()), sleep=lab.api.sleep, new_key=lambda: next(keys)).run()
    asked = [r for r in lab.api.requests if r.url.path.endswith("/step-work")]
    assert [r.headers["idempotency-key"] for r in asked] == ["key-a"] * 3 + ["key-b"]
    assert {r.headers["step-connection"] for r in asked} == {"named"}
    assert len(lab.api.orchestrator.step_results(lab.run_id)) == 1


async def test_a_step_that_never_names_its_connection_is_never_run(lab: Lab) -> None:
    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", [{"n": 1}], {"fields": {}}))
    lab.api.m9_before_connection_id = 1_000
    with pytest.raises(Unreachable, match="does not name its connection"):
        await lab.executor(lab.box(), StubTools(())).run()
    assert lab.api.orchestrator.step_results(lab.run_id) == []


async def test_a_lost_report_answer_is_not_a_failure(lab: Lab) -> None:
    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", [{"n": 1}], {"fields": {}}))
    lab.api.lose_next_result_answer = True
    await lab.executor(lab.box(), StubTools(())).run()
    assert len(lab.api.orchestrator.step_results(lab.run_id)) == 1


async def test_a_refused_report_is_raised_not_swallowed(lab: Lab) -> None:
    """``run.step_not_found`` is the expected answer only to a repeat after a lost answer."""
    from oaf_box.agent.errors import Refused

    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", [{"n": 1}], {"fields": {}}))
    lab.api.orchestrator.fail_next("report_step_result", "run.step_not_found")
    with pytest.raises(Refused):
        await lab.executor(lab.box(), StubTools(())).run()


async def test_a_kind_the_executor_does_not_run_fails_the_step(lab: Lab) -> None:
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("data.unknown", [{"n": 1}], {}, mode="per_item")
    )
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "failed"
    assert result.error is not None and result.error.details == {"reason": "kind_not_supported"}


async def test_a_large_tool_event_keeps_its_metadata_and_drops_its_data(lab: Lab) -> None:
    """An event payload over M9's 64 KiB bound is never sent whole and never dropped: its data
    fields are replaced, its ids and flags kept."""
    tools = StubTools((descriptor(READ, effect="read"),))
    big = {"blob": "x" * 70_000}
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment("tool.call", [{"n": 1}], {"args": big}, tool=READ, threshold=1_000_000),
    )
    await lab.executor(lab.box(), tools).run()
    started = next(e for e in lab.api.received if e.type == "run.tool_call.started")
    assert started.payload["input"] == {"omitted": "too_large"}
    assert started.payload["tool_id"] == READ.tool_id
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "succeeded"


async def test_the_box_agent_runs_the_executor_for_a_workflow_run(lab: Lab, tmp_path: Path) -> None:
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("data.set", [{"n": 1}], {"fields": {"seen": True}})
    )
    run_dir = tmp_path / "box"
    token, fencing = lab.api.claim(lab.run_id)
    run_dir.mkdir()
    (run_dir / "run_token").write_text(token)
    (run_dir / "fencing").write_text(str(fencing))
    code = await run_box(
        run_by_kind,
        run_dir=run_dir,
        env=box_env(lab.run_id),
        transport=lab.api.transport,
        handle_sigterm=False,
    )
    assert code == EXIT_OK
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.outputs["main"] == [{"n": 1, "seen": True}]


async def test_executor_opens_no_listening_socket(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0004 point 3: the executor makes outgoing calls only. Every way a Python process in this
    box could start listening is recorded while a box runs workflow steps with its real tool
    library, and none is used."""
    opened: list[str] = []

    def record(name: str) -> Any:
        def refuse(*args: object, **kwargs: object) -> None:
            opened.append(name)
            raise OSError(f"planted: {name} is not allowed in the executor")

        return refuse

    monkeypatch.setattr(socket.socket, "bind", record("bind"))
    monkeypatch.setattr(socket.socket, "listen", record("listen"))
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_server", record("create_server"))
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_unix_server", record("create_unix_server"))
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("data.set", [{"n": 1}], {"fields": {"seen": True}})
    )
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "output.write_file",
            [{"n": 1}],
            {"name": "a", "content_type": "text/plain", "content": "a"},
        ),
    )
    from oaf_box.executor.outputs import file_pin

    lab.allow(file_pin("output.write_file"), approval_off=True, reconcile=False)
    client = lab.box()
    await run_workflow(client, runner=box_tool_runner)
    assert opened == []
    assert len(lab.api.orchestrator.step_results(lab.run_id)) == 2


async def test_a_box_that_exits_70_says_why_on_the_run_log(lab: Lab, tmp_path: Path) -> None:
    """The beta tester's run (OpenAgenticFramework#635): an ``output.artifact`` step whose ledger
    call M9 refuses ``platform.unavailable`` (503). The box still exits 70, and before it does the
    run's log says which code, which call and which status, where it used to say nothing."""
    from oaf_box.agent.errors import EXIT_SOFTWARE

    item = {"json": '{"stories": [{"id": "s1", "title": "t", "topic": "Software"}]}'}
    settings = {
        "name": "hacker-news-topics.json",
        "content": item["json"],
        "content_type": "application/json",
    }
    lab.api.orchestrator.assign_step(lab.run_id, assignment("output.artifact", [item], settings))

    async def unavailable(request: httpx.Request) -> httpx.Response:
        # M9's answer on the tester's install: the gateway's envelope, status 503.
        if request.method == "POST" and request.url.path.endswith("/operations"):
            lab.api.requests.append(request)
            body = {"error": {"code": "platform.unavailable", "details": {}}}
            return httpx.Response(503, json=body)
        return await lab.api.transport.handle_async_request(request)

    run_dir = tmp_path / "box"
    token, fencing = lab.api.claim(lab.run_id)
    run_dir.mkdir()
    (run_dir / "run_token").write_text(token)
    (run_dir / "fencing").write_text(str(fencing))
    code = await run_box(
        run_by_kind,
        run_dir=run_dir,
        env=box_env(lab.run_id),
        transport=httpx.MockTransport(unavailable),
        sleep=lab.api.sleep,
        handle_sigterm=False,
    )
    assert code == EXIT_SOFTWARE
    lines = [e.payload["line"] for e in lab.api.received if e.type == "run.log.appended"]
    assert lines == [
        "oaf-box: stopping with exit 70: platform.unavailable: the platform could not serve a "
        f"call to POST /v1/runs/{lab.run_id}/operations (HTTP 503)"
    ]
