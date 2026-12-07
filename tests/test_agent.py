# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The box agent: tokens, the client's stop rules, the event sender, and the box's lifetime.

Every test drives the box over HTTP against ``FakeApi`` (``tests/fake_api.py``), which answers from
the kernel's ``FakeOrchestrator``: a stale fencing, a revoked token and a run end are M9's own
answers, not this file's.
"""

import asyncio
import os
import signal
from pathlib import Path
from typing import Any

import httpx
import pytest

from oaf_box.agent import (
    EXIT_CONFIG,
    EXIT_NOPERM,
    EXIT_OK,
    EXIT_TEMPFAIL,
    BoxClient,
    BoxTokens,
    TokenUnavailable,
    run_box,
)
from oaf_box.agent.client import args_digest, new_http_client
from oaf_box.agent.errors import EXIT_SOFTWARE, StaleFencing, TokenExpired
from oaf_box.agent.events import MAX_BACKOFF_S, MAX_BATCH
from tests.fake_api import API_URL, BROKER_TOKEN, BROKER_URL, FakeApi, box_env

LOG = [{"kind": "emit_log", "line": "one"}, {"kind": "sleep", "seconds": 60}]


@pytest.fixture
def fake_api() -> FakeApi:
    return FakeApi()


async def _box(
    fake_api: FakeApi, tmp_path: Path, actions: list[dict[str, Any]] = LOG
) -> tuple[str, dict[str, str]]:
    run_id = await fake_api.start_diagnostic(actions)
    env = fake_api.box_files(tmp_path / "run", run_id)
    return run_id, env


async def _client(fake_api: FakeApi, tmp_path: Path) -> tuple[str, BoxClient]:
    run_id, env = await _box(fake_api, tmp_path)
    tokens = BoxTokens.load(tmp_path / "run", env)
    client = BoxClient(tokens, new_http_client(fake_api.transport))
    client.events.sleep = fake_api.sleep
    return run_id, client


def _event_posts(fake_api: FakeApi, run_id: str) -> list[int]:
    """How many events each ``appendRunEvents`` request carried, in order."""
    import json

    return [
        len(json.loads(r.content)["events"])
        for r in fake_api.requests
        if r.method == "POST" and r.url.path == f"/v1/runs/{run_id}/events"
    ]


# ---------------------------------------------------------------- the issue's five, agent side


async def test_expired_token_stops_box_with_clear_error(
    fake_api: FakeApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id, env = await _box(fake_api, tmp_path)
    fake_api.expire_run_token(run_id)

    async def entry(client: BoxClient) -> None:
        await client.get_run()

    code = await run_box(entry, run_dir=tmp_path / "run", env=env, transport=fake_api.transport)

    assert code == EXIT_NOPERM == 77
    assert "oaf-box: run token expired" in capsys.readouterr().err


async def test_events_sent_while_api_unreachable_delivered_in_order(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id, client = await _client(fake_api, tmp_path)
    fake_api.down_for(seconds=10)

    for i in range(100):
        client.events.emit("run.log.appended", {"line": f"line {i}", "i": i})
    await asyncio.sleep(0)
    assert fake_api.refused_connections >= 1  # the outage was met, not skipped
    await client.events.flush(timeout=5)

    assert [e.payload["i"] for e in fake_api.received] == list(range(100))
    assert fake_api.now >= 10  # delivered only after the outage's ten seconds
    assert all(n <= MAX_BATCH for n in _event_posts(fake_api, run_id))
    # Once each, in M9's own store too: nothing was stored twice by a retry.
    stored = [e for e in fake_api.events(run_id) if e.type == "run.log.appended"]
    assert [e.payload["i"] for e in stored] == list(range(100))


async def test_stale_fencing_stops_box_at_once(
    fake_api: FakeApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id, env = await _box(fake_api, tmp_path)
    after_stale: list[int] = []

    async def entry(client: BoxClient) -> None:
        client.events.emit("run.log.appended", {"line": "before"})
        await client.events.flush()
        # Another worker took the run over. A takeover also revokes this claim's credential, which
        # M9 checks first; the stale answer is what a box sees in the window before that lands.
        fake_api.orchestrator.fail_next("append_events", "run_operation.stale_fencing")
        client.events.emit("run.log.appended", {"line": "stale"})
        # The sender meets the stale answer in the background; the box must stop now, not after
        # this hour-long sleep.
        await asyncio.sleep(3600)
        after_stale.append(1)

    began = asyncio.get_running_loop().time()
    code = await asyncio.wait_for(
        run_box(entry, run_dir=tmp_path / "run", env=env, transport=fake_api.transport), 5
    )

    assert asyncio.get_running_loop().time() - began < 1
    assert code == EXIT_TEMPFAIL == 75
    assert after_stale == []
    assert "stale" in capsys.readouterr().err
    assert [e.payload["line"] for e in fake_api.received] == ["before"]
    # Nothing more was sent after the refused request: it is the last one the API saw.
    last = fake_api.requests[-1]
    assert last.method == "POST" and last.url.path == f"/v1/runs/{run_id}/events"
    assert b'"stale"' in last.content


# ---------------------------------------------------------------- stop rules in the client


async def test_after_a_stop_answer_no_call_is_sent(fake_api: FakeApi, tmp_path: Path) -> None:
    _, client = await _client(fake_api, tmp_path)
    fake_api.orchestrator.fail_next("append_events", "run_operation.stale_fencing")
    with pytest.raises(StaleFencing):
        await client.append_events([{"type": "run.log.appended", "payload": {"line": "x"}}])
    sent = len(fake_api.requests)

    for call in (client.get_run(), client.read_own_events(), client.get_pending_action("pact_x")):
        with pytest.raises(StaleFencing):
            await call

    assert len(fake_api.requests) == sent


async def test_backoff_doubles_and_never_exceeds_60_seconds(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    _, client = await _client(fake_api, tmp_path)
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        await fake_api.sleep(delay)

    client.events.sleep = sleep
    fake_api.down_for(seconds=600)
    client.events.emit("run.log.appended", {"line": "x"})
    await client.events.flush(timeout=5)

    assert delays[:4] == [0.5, 1.0, 2.0, 4.0]
    assert max(delays) == MAX_BACKOFF_S == 60.0
    assert len(fake_api.received) == 1


async def test_event_not_box_reportable_or_too_large_refused_before_queueing(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    _, client = await _client(fake_api, tmp_path)
    with pytest.raises(ValueError, match="box-reportable"):
        client.events.emit("run.run.succeeded", {})
    with pytest.raises(ValueError, match="64 KiB"):
        client.events.emit("run.log.appended", {"line": "x" * 65536})
    assert client.events.queued == 0


async def test_run_ended_drops_later_events_without_failing(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id, client = await _client(fake_api, tmp_path)
    client.events.emit("run.engine.finished", {"usage": "unknown"})
    client.events.emit("run.log.appended", {"line": "after the end"})
    await client.events.flush(timeout=5)

    assert client.events.ended
    assert [e.type for e in fake_api.received] == ["run.engine.finished"]
    assert fake_api.orchestrator._rows[run_id].status == "succeeded"


# ---------------------------------------------------------------- the box's lifetime


async def test_sigterm_flushes_and_exits_0(fake_api: FakeApi, tmp_path: Path) -> None:
    run_id, env = await _box(fake_api, tmp_path)

    async def entry(client: BoxClient) -> None:
        for i in range(3):
            client.events.emit("run.log.appended", {"line": f"queued {i}"})
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
        await asyncio.sleep(3600)

    code = await asyncio.wait_for(
        run_box(entry, run_dir=tmp_path / "run", env=env, transport=fake_api.transport), 10
    )

    assert code == EXIT_OK
    assert [e.payload["line"] for e in fake_api.received] == [f"queued {i}" for i in range(3)]


async def test_sigterm_during_outage_still_exits_0_within_5_seconds(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    _, env = await _box(fake_api, tmp_path)
    fake_api.down_for(seconds=10**6)

    async def entry(client: BoxClient) -> None:
        client.events.emit("run.log.appended", {"line": "never delivered"})
        asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
        await asyncio.sleep(3600)

    async def real_sleep(delay: float) -> None:
        await asyncio.sleep(min(delay, 0.01))

    began = asyncio.get_running_loop().time()
    code = await run_box(
        entry, run_dir=tmp_path / "run", env=env, transport=fake_api.transport, sleep=real_sleep
    )

    assert code == EXIT_OK
    assert asyncio.get_running_loop().time() - began < 6


@pytest.mark.parametrize("missing", ["run_token", "fencing"])
async def test_missing_file_exits_78_run_token_unavailable(
    fake_api: FakeApi, tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    _, env = await _box(fake_api, tmp_path)
    (tmp_path / "run" / missing).unlink()

    async def entry(client: BoxClient) -> None:
        raise AssertionError("the work must not start")

    code = await run_box(
        entry, run_dir=tmp_path / "run", env=env, transport=fake_api.transport, ready_deadline_s=0
    )

    assert code == EXIT_CONFIG == 78
    assert "oaf-box: run token unavailable" in capsys.readouterr().err
    assert fake_api.requests == []


def test_unreadable_or_malformed_files_are_unavailable(tmp_path: Path) -> None:
    env = box_env("run_planted")
    run_dir = tmp_path / "run"
    (run_dir / "run_token").mkdir(parents=True)  # a directory where the file should be
    (run_dir / "fencing").write_text("1")
    with pytest.raises(TokenUnavailable, match="run token unavailable"):
        BoxTokens.load(run_dir, env)
    (run_dir / "run_token").rmdir()
    (run_dir / "run_token").write_text("token")
    for bad in ("0", "-1", "one", ""):
        (run_dir / "fencing").write_text(bad)
        with pytest.raises(TokenUnavailable, match="run token unavailable"):
            BoxTokens.load(run_dir, env)


def test_tokens_are_read_from_files_and_never_shown(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "run_token").write_text("planted-run-token\n")
    (run_dir / "fencing").write_text("3\n")
    # A run token in the environment is ignored: the file is the only channel.
    env = {**box_env("run_planted"), "OAF_RUN_TOKEN": "from-the-environment"}

    tokens = BoxTokens.load(run_dir, env)

    assert tokens.run_token.get_secret_value() == "planted-run-token"
    assert tokens.fencing == 3
    shown = repr(tokens) + str(tokens)
    assert "planted-run-token" not in shown and BROKER_TOKEN not in shown


async def test_each_token_goes_only_to_its_own_side(fake_api: FakeApi, tmp_path: Path) -> None:
    """The run token only to the relay, the broker token only to the broker (ADR 0019 rule 2)."""
    run_id, env = await _box(
        fake_api,
        tmp_path,
        [{"kind": "brokered_call"}, {"kind": "llm_call", "model": "diag"}, {"kind": "succeed"}],
    )
    run_token = (tmp_path / "run" / "run_token").read_text()
    from oaf_box.diagnostic import run_diagnostic

    code = await run_box(
        run_diagnostic, run_dir=tmp_path / "run", env=env, transport=fake_api.transport
    )

    assert code == EXIT_OK
    api = [r for r in fake_api.requests if str(r.url).startswith(API_URL)]
    broker = [r for r in fake_api.requests if str(r.url).startswith(BROKER_URL)]
    assert api and broker
    for request in api:
        assert BROKER_TOKEN.encode() not in request.content
        assert all(BROKER_TOKEN not in v for v in request.headers.values())
        assert request.headers["authorization"] == f"Bearer {run_token}"
    for request in broker:
        assert all(run_token not in v for v in request.headers.values())
        assert request.headers["authorization"] == f"Bearer {BROKER_TOKEN}"
    assert fake_api.orchestrator._rows[run_id].status == "succeeded"


# ---------------------------------------------------------------- review round 1


async def test_lost_answer_is_read_back_not_stored_twice(fake_api: FakeApi, tmp_path: Path) -> None:
    """M9 stored the batch and the answer was lost: the box reads back, sends only the rest."""
    run_id, client = await _client(fake_api, tmp_path)
    client.events.emit("run.log.appended", {"line": "first"})
    await client.events.flush(timeout=5)
    fake_api.lose_next_events_answer = True
    for i in range(3):
        client.events.emit("run.log.appended", {"line": f"lost answer {i}"})
    await asyncio.sleep(0)
    client.events.emit("run.log.appended", {"line": "after"})
    await client.events.flush(timeout=5)

    lines = [e.payload["line"] for e in fake_api.events(run_id) if e.type == "run.log.appended"]
    assert lines == ["first", "lost answer 0", "lost answer 1", "lost answer 2", "after"]
    assert client.events.reconciled == 3


async def test_lost_answer_on_a_terminal_event_is_not_sent_again(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    run_id, client = await _client(fake_api, tmp_path)
    client.events.emit("run.log.appended", {"line": "before"})
    await client.events.flush(timeout=5)
    fake_api.lose_next_events_answer = True
    client.events.emit("run.engine.finished", {"usage": "unknown"})
    with pytest.raises(TokenExpired):  # the run ended and its credential went with it
        await client.events.flush(timeout=5)

    finished = [e for e in fake_api.events(run_id) if e.type == "run.engine.finished"]
    assert len(finished) == 1
    assert fake_api.orchestrator._rows[run_id].status == "succeeded"


async def test_unexpected_work_error_still_delivers_queued_events(
    fake_api: FakeApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, env = await _box(fake_api, tmp_path)

    async def entry(client: BoxClient) -> None:
        client.events.emit("run.log.appended", {"line": "reported before the failure"})
        raise RuntimeError("planted")

    fake_api.down_for(seconds=5)  # the event is still queued when the work fails
    code = await run_box(
        entry,
        run_dir=tmp_path / "run",
        env=env,
        transport=fake_api.transport,
        sleep=fake_api.sleep,
    )

    assert code == EXIT_SOFTWARE
    assert "RuntimeError" in capsys.readouterr().err
    assert [e.payload["line"] for e in fake_api.received] == [
        "reported before the failure",
        "oaf-box: stopping with exit 70: box.failed: the box ended unexpectedly: RuntimeError",
    ]


def test_failure_reason_names_code_call_and_status_never_a_body() -> None:
    """Every exit-70 cause read as ``(code, message)`` (OpenAgenticFramework#635)."""
    from oaf_box.agent.errors import Refused, Unreachable
    from oaf_box.agent.main import BOX_FAILED, failure_reason

    refused = Refused("request.validation", status=400, details={"secret": "never shown"})
    refused.where = "POST /v1/runs/run_x/operations"
    assert failure_reason(refused) == (
        "request.validation",
        "the platform refused a call to POST /v1/runs/run_x/operations (HTTP 400)",
    )
    answered = Unreachable(503, "platform.unavailable", code="platform.unavailable")
    assert failure_reason(answered) == (
        "platform.unavailable",
        "the platform could not serve a call (HTTP 503)",
    )
    lost = Unreachable(0, "planted free text: sk-not-shown", maybe_delivered=False)
    assert failure_reason(lost) == (
        BOX_FAILED,
        "no usable answer to a call (no answer)",
    )
    assert failure_reason(KeyError("token-value")) == (
        BOX_FAILED,
        "the box ended unexpectedly: KeyError",
    )


async def test_refused_token_is_a_wait_only_after_m9_confirmed_the_wait(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    """The token is refused on the very call that asks for the approval: M9 never answered that
    the run waits, so this is an expired token (77), not a wait (0)."""
    from oaf_box.diagnostic import run_diagnostic

    run_id, env = await _box(fake_api, tmp_path, [{"kind": "wait_for_approval"}])

    def expire_on_create(request: httpx.Request) -> None:
        if request.method == "POST" and request.url.path == "/v1/pending-actions":
            fake_api.expire_run_token(run_id)

    fake_api.before_request = expire_on_create
    code = await run_box(
        run_diagnostic,
        run_dir=tmp_path / "run",
        env=env,
        transport=fake_api.transport,
    )

    assert code == EXIT_NOPERM
    assert fake_api.orchestrator._rows[run_id].status != "waiting"


# ---------------------------------------------------------------- review round 2


async def test_events_queued_during_a_lost_request_are_still_sent(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    """The read-back may acknowledge only the batch whose answer was lost. Here an event that
    looks like one queued during that request is already in the run's stream (planted as another
    writer), and the queued event must still be sent, not taken as acknowledged."""
    run_id, client = await _client(fake_api, tmp_path)
    client.events.emit("run.log.appended", {"line": "first"})
    await client.events.flush(timeout=5)
    row = fake_api.orchestrator._rows[run_id]

    def during_the_request(request: httpx.Request) -> None:
        if request.method == "POST" and request.url.path.endswith("/events"):
            # Queued by the box while the batch is in flight.
            client.events.emit("run.log.appended", {"line": "queued during the request"})
        elif request.method == "GET" and request.url.path.endswith("/events"):
            # Before the read-back is answered, a look-alike of it is already stored.
            fake_api.before_request = None
            fake_api.orchestrator._emit(
                row, "run.log.appended", {"line": "queued during the request"}
            )

    fake_api.lose_next_events_answer = True
    fake_api.before_request = during_the_request
    client.events.emit("run.log.appended", {"line": "lost answer"})
    await client.events.flush(timeout=5)

    lines = [e.payload["line"] for e in fake_api.received]
    assert lines == ["first", "lost answer", "queued during the request"]
    assert client.events.reconciled == 1


async def test_error_exit_keeps_the_stale_fencing_status(
    fake_api: FakeApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, env = await _box(fake_api, tmp_path)
    fake_api.orchestrator.fail_next("append_events", "run_operation.stale_fencing")

    async def entry(client: BoxClient) -> None:
        client.events.emit("run.log.appended", {"line": "x"})
        raise RuntimeError("planted")

    code = await run_box(entry, run_dir=tmp_path / "run", env=env, transport=fake_api.transport)

    assert code == EXIT_TEMPFAIL
    assert "stale" in capsys.readouterr().err


async def test_error_exit_keeps_the_token_expired_status(
    fake_api: FakeApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id, env = await _box(fake_api, tmp_path)

    async def entry(client: BoxClient) -> None:
        client.events.emit("run.log.appended", {"line": "x"})
        fake_api.expire_run_token(run_id)
        raise RuntimeError("planted")

    code = await run_box(entry, run_dir=tmp_path / "run", env=env, transport=fake_api.transport)

    assert code == EXIT_NOPERM
    assert "oaf-box: run token expired" in capsys.readouterr().err


def _register(fake_api: FakeApi, tool_id: str) -> Any:
    """Plant a pinned tool on the fake, as its diagnostic pseudo-tools are planted.

    The fake refuses a tool no test added -- "a tool no test added is a test bug" -- which is the
    right default and means a test must say which tool it is proposing.
    """
    # **The fake's `ToolUseSetting`, not the contract's.** Two classes carry that name -- the
    # contract's (`m05_tools`) has the two approval flags, and the fake's (`fakes.m09_orchestrator`)
    # also carries `effect` and `has_reconcile`, which is what the gate reads. Importing the wrong
    # one fails with `'ToolUseSetting' object has no attribute 'effect'`.
    from oaf_kernel.definitions import ToolPin
    from oaf_kernel.fakes.m09_orchestrator import ToolUseSetting

    pin = ToolPin(
        package=None,
        package_version=None,
        tool_id=tool_id,
        schema_version=1,
        identity_digest=None,
    )
    fake_api.orchestrator.add_tool(
        pin,
        ToolUseSetting(
            effect="write_act", approval_off=True, safe_after_untrusted=False, has_reconcile=False
        ),
    )
    return pin


def _begin_bodies(fake_api: FakeApi, run_id: str) -> list[dict[str, Any]]:
    """Every ``beginOperation`` body this run sent, as JSON, read off the recorded requests.

    The body is what M9 receives, and it is what went wrong: asserting the client's *arguments*
    would have passed while the field was dropped on its way into the request.
    """
    import json

    out = []
    for request in fake_api.requests:
        if request.method == "POST" and request.url.path.endswith(f"/runs/{run_id}/operations"):
            out.append(json.loads(request.content))
    return out


async def test_begin_operation_sends_the_proposed_call(fake_api: FakeApi, tmp_path: Path) -> None:
    """**The fault this file exists to have caught** (oaf-orchestrator#135).

    The engine put the call on its ``OperationIntent``, the kernel declared the field, M9 stored
    and served it -- and a live build still showed ``proposed_call`` NULL on **every** ledger row,
    because this client builds the request body by hand and the field was not in it.

    So the assertion is on the body as M9 receives it, through the real client and the real
    request path, not on the client's arguments. The fake validates it as the kernel's
    ``OperationIntent``, which is what makes "it arrived" mean something.
    """
    from oaf_kernel.contracts.m09_orchestrator import ProposedCall

    run_id, client = await _client(fake_api, tmp_path)
    pin = _register(fake_api, "git.open_pull_request")
    args = {"title": "Add the thing", "body": "as discussed"}
    digest = args_digest(args)
    await client.begin_operation(
        "step-1", 0, pin, digest, ProposedCall(schema_version=1, input=args)
    )
    sent = _begin_bodies(fake_api, run_id)
    assert sent, "no beginOperation request was made"
    assert sent[-1].get("proposed_call") == {"schema_version": 1, "input": args}, sent[-1]
    # And the digest it travels with is the digest of that very input, which is what M9 and the
    # engine both check before anything is executed.
    assert sent[-1]["args_digest"] == digest


async def test_begin_operation_omits_the_call_when_there_is_none(
    fake_api: FakeApi, tmp_path: Path
) -> None:
    """Omitted entirely, never sent as null.

    M9's models are ``extra="forbid"``, so a key an older reader does not know is **refused**
    rather than ignored -- which is why "send null" is not a safe default and why an engine that
    does not pass a call must produce a body without the key at all.
    """
    run_id, client = await _client(fake_api, tmp_path)
    pin = _register(fake_api, "git.open_pull_request")
    await client.begin_operation("step-1", 0, pin, args_digest({"title": "x"}))
    sent = _begin_bodies(fake_api, run_id)
    assert sent, "no beginOperation request was made"
    assert "proposed_call" not in sent[-1], sent[-1]
