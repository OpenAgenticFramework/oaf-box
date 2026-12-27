# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Each invocation: a fresh, limited subprocess with nothing of the box's in it."""

import os
import resource
from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m09_orchestrator import CodeSource

from oaf_box.coderunner import server
from oaf_box.coderunner.helper import RLIMIT_AS_BYTES, RLIMIT_FSIZE_BYTES
from oaf_box.coderunner.sandbox import process_limit_hit
from oaf_box.executor import ExecutorLoop
from tests.coderunner.conftest import Runner
from tests.executor.conftest import Lab, StubTools, assignment


async def _run_code(
    lab: Lab,
    runner: Runner,
    source: str,
    items: list[dict[str, Any]],
    *,
    mode: str = "per_item",
    timeout_s: int = 30,
) -> Any:
    step = assignment("data.code", items, {}, mode=mode, timeout_s=timeout_s)
    step = step.model_copy(update={"code": CodeSource(source=source)})
    lab.api.orchestrator.assign_step(lab.run_id, step)
    client = lab.box(reclaim=bool(lab.clients))
    loop = ExecutorLoop(
        client,
        StubTools(()),
        sleep=lab.api.sleep,
        channel=runner.channel,
    )
    await loop.run()
    return lab.api.orchestrator.step_results(lab.run_id)[-1]


async def test_code_node_cannot_read_tokens_env_or_network(
    lab: Lab, runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The invocation's environment is the sandbox's own: nothing of the code runner's (the box's)
    environment reaches it, and the executor's token files are not on its filesystem. The network
    half needs the container (``--network none``): ``tests/image``."""
    monkeypatch.setenv("OAF_RUN_TOKEN", "planted-run-token")
    monkeypatch.setenv("OAF_BROKER_TOKEN", "planted-broker-token")
    source = """
import os
def run(item):
    found = {"env": dict(os.environ)}
    for path in ("/run/oaf/run_token", "/run/oaf/broker_token"):
        try:
            with open(path) as handle:
                found[path] = handle.read()
        except OSError as refused:
            found[path] = type(refused).__name__
    return found
"""
    result = await _run_code(lab, runner, source, [{}])
    [found] = result.outputs["main"]
    env = found["env"]
    assert "planted" not in repr(env)
    assert set(env) <= set(server.SANDBOX_ENV) | {"HOME", "TMPDIR", "LC_CTYPE"}
    assert found["/run/oaf/run_token"] in ("FileNotFoundError", "PermissionError")


async def test_each_invocation_runs_under_the_limits(lab: Lab, runner: Runner) -> None:
    source = """
import resource
def run(item):
    return {name: list(resource.getrlimit(getattr(resource, name)))
            for name in ("RLIMIT_AS", "RLIMIT_CPU", "RLIMIT_FSIZE")}
"""
    result = await _run_code(lab, runner, source, [{}], timeout_s=7)
    [limits] = result.outputs["main"]
    assert limits == {
        "RLIMIT_AS": [RLIMIT_AS_BYTES, RLIMIT_AS_BYTES],
        "RLIMIT_CPU": [7, 8],
        "RLIMIT_FSIZE": [RLIMIT_FSIZE_BYTES, RLIMIT_FSIZE_BYTES],
    }
    assert resource.getrlimit(resource.RLIMIT_AS)[0] != RLIMIT_AS_BYTES  # not the test's own


async def test_timeout_is_node_error_naming_limit(lab: Lab, runner: Runner) -> None:
    result = await _run_code(
        lab, runner, "def run(item):\n    while True:\n        pass\n", [{}], timeout_s=1
    )
    [error] = result.item_errors
    assert error.code == "step.timeout"
    assert error.details == {"limit": "timeout_s", "value": 1}


async def test_state_not_carried_between_invocations(lab: Lab, runner: Runner) -> None:
    source = """
import os, sys
def run(item):
    seen = {"module": hasattr(sys, "_planted"), "file": os.path.exists("left-behind")}
    sys._planted = True
    with open("left-behind", "w") as handle:
        handle.write("x")
    return seen
"""
    result = await _run_code(lab, runner, source, [{}, {}, {}])
    assert result.outputs["main"] == [{"module": False, "file": False}] * 3, result


async def test_a_code_error_is_the_items_error_with_the_traceback_in_the_log(
    lab: Lab, runner: Runner
) -> None:
    source = "def run(item):\n    print('working on', item['n'])\n    return {'r': 1 / item['n']}\n"
    result = await _run_code(lab, runner, source, [{"n": 1}, {"n": 0}])
    assert result.outputs["main"] == [{"r": 1.0}]
    [error] = result.item_errors
    assert (error.code, error.item_index) == ("step.code_error", 1)
    assert "ZeroDivisionError" not in error.message
    lines = [e.payload["line"] for e in lab.api.received if e.type == "run.log.appended"]
    assert any("working on 1" in line for line in lines)
    assert any("ZeroDivisionError" in line and line.startswith("[item 1]") for line in lines)


async def test_cannot_create_a_process_is_the_process_limit(
    lab: Lab, runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The system refusing a process, when the code runner starts the invocation or inside the
    code, is ``step.process_limit``."""

    def refused(*args: object, **kwargs: object) -> None:
        raise BlockingIOError(11, "Resource temporarily unavailable")

    monkeypatch.setattr(server.subprocess, "Popen", refused)
    result = await _run_code(lab, runner, "def run(item):\n    return item\n", [{}])
    [error] = result.item_errors
    assert error.code == "step.process_limit"


async def test_a_refused_thread_inside_the_code_is_the_process_limit(
    lab: Lab, runner: Runner
) -> None:
    source = 'def run(item):\n    raise RuntimeError("can\'t start new thread")\n'
    result = await _run_code(lab, runner, source, [{}])
    assert result.item_errors[0].code == "step.process_limit"


def test_process_limit_is_read_through_the_cause_chain() -> None:
    try:
        try:
            raise BlockingIOError(11, "fork")
        except BlockingIOError as inner:
            raise ValueError("wrapped") from inner
    except ValueError as outer:
        assert process_limit_hit(outer)
    assert not process_limit_hit(ValueError("plain"))


async def test_a_sleeping_code_is_stopped_by_the_wall_clock(lab: Lab, runner: Runner) -> None:
    """Code that uses no CPU is past ``RLIMIT_CPU``'s reach: the runner's own deadline stops it."""
    result = await _run_code(
        lab, runner, "import time\ndef run(item):\n    time.sleep(30)\n", [{}], timeout_s=1
    )
    [error] = result.item_errors
    assert error.code == "step.timeout"


async def test_cpu_used_faster_than_the_clock_is_a_timeout(lab: Lab, runner: Runner) -> None:
    """Threads that release the GIL burn CPU faster than wall time, so ``RLIMIT_CPU`` (SIGXCPU)
    stops the code before the wall clock does; that is the same timeout, naming the limit."""
    source = """
import hashlib, threading
def spin():
    block = b"x" * (32 << 20)
    while True:
        hashlib.sha256(block).digest()
def run(item):
    for _ in range(4):
        threading.Thread(target=spin, daemon=True).start()
    spin()
"""
    result = await _run_code(lab, runner, source, [{}], timeout_s=3)
    [error] = result.item_errors
    assert error.code == "step.timeout"
    lines = [e.payload["line"] for e in lab.api.received if e.type == "run.log.appended"]
    assert any("CPU limit" in line for line in lines)


# ---------------------------------------------------------------------- round 1: hostile code


async def test_setsid_grandchildren_die_with_the_invocation(
    lab: Lab, runner: Runner, tmp_path: Path
) -> None:
    """Code that double-forks a grandchild into its own session and returns at once: the
    grandchild is re-parented to the runner (a child subreaper) and killed when the invocation
    ends. The same at the deadline, for code that never returns."""
    import time

    source = """
import os, time
def run(item):
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            with open(item["pidfile"], "w") as handle:
                handle.write(str(os.getpid()))
            time.sleep(120)
        os._exit(0)
    time.sleep(0.3)
    if item["hang"]:
        while True:
            pass
    return {"ok": True}
"""
    pidfiles = [tmp_path / "returned.pid", tmp_path / "hung.pid"]
    items = [
        {"pidfile": str(pidfiles[0]), "hang": False},
        {"pidfile": str(pidfiles[1]), "hang": True},
    ]
    result = await _run_code(lab, runner, source, items, timeout_s=2)
    assert result.outputs["main"] == [{"ok": True}]
    assert [e.code for e in result.item_errors] == ["step.timeout"]
    for pidfile in pidfiles:
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"grandchild {pid} outlived its invocation")


async def test_the_process_group_is_killed_before_the_walk_of_proc(
    lab: Lab, runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk is slow when a fork bomb fills the container's memory, so the processes the code
    forked are already dead when it starts (oaf-runner#15)."""
    import time

    pidfile = tmp_path / "forked.pid"
    source = """
import os, time
def run(item):
    child = os.fork()
    if child == 0:
        time.sleep(120)
    with open(item["pidfile"], "w") as handle:
        handle.write(str(child))
    return {"ok": True}
"""
    walk = server._kill_new
    dead_before_the_walk: list[bool] = []

    def gone(pid: int) -> bool:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return True
        return stat[stat.rindex(")") + 2] in "ZX"

    def watched(before: set[int]) -> None:
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 3
        while not gone(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        dead_before_the_walk.append(gone(pid))
        walk(before)

    monkeypatch.setattr(server, "_kill_new", watched)
    result = await _run_code(lab, runner, source, [{"pidfile": str(pidfile)}])
    assert result.outputs["main"] == [{"ok": True}]
    assert dead_before_the_walk == [True]


async def test_out_of_memory_takes_the_code_before_the_runner(lab: Lab, runner: Runner) -> None:
    """The kernel's out-of-memory kill prefers the invocation and what it forks: the code runner is
    PID 1 in its container, and its end is the container's (oaf-runner#15)."""
    source = """
import os
def run(item):
    read, write = os.pipe()
    if os.fork() == 0:
        os.write(write, open("/proc/self/oom_score_adj").read().encode())
        os._exit(0)
    own = open("/proc/self/oom_score_adj").read()
    return {"own": int(own), "forked": int(os.read(read, 16))}
"""
    result = await _run_code(lab, runner, source, [{}])
    assert result.outputs["main"] == [{"own": 1000, "forked": 1000}]
    assert int(Path("/proc/self/oom_score_adj").read_text()) < 1000


async def test_user_code_cannot_read_the_channel_secret(lab: Lab, runner: Runner) -> None:
    """The runner removed its copy of the secret and is not dumpable before any code ran, so code
    of the same user can neither read the file nor the runner's memory or environment."""
    source = """
import os
def run(item):
    found = {}
    runner = os.getppid()
    for path in (item["secret"], f"/proc/{runner}/environ", f"/proc/{runner}/mem"):
        try:
            with open(path, "rb") as handle:
                handle.read(16)
            found[path] = "read"
        except OSError as refused:
            found[path] = type(refused).__name__
    return found
"""
    result = await _run_code(lab, runner, source, [{"secret": str(runner.runner_secret)}])
    [found] = result.outputs["main"]
    assert "read" not in found.values(), found
    assert not runner.runner_secret.exists()


async def test_a_closed_child_channel_is_a_code_error_and_the_runner_keeps_serving(
    lab: Lab, runner: Runner
) -> None:
    source = """
import oaf, time
def run(item):
    if item["close"]:
        oaf._channel.close()
        time.sleep(30)
    return {"ok": True}
"""
    result = await _run_code(lab, runner, source, [{"close": True}, {"close": False}], timeout_s=10)
    assert result.outputs["main"] == [{"ok": True}]
    [error] = result.item_errors
    assert (error.code, error.item_index) == ("step.code_error", 0)


async def test_a_slow_drip_frame_from_the_code_is_a_timeout(lab: Lab, runner: Runner) -> None:
    """Code that sends the runner a frame one byte at a time: the runner reads it under the
    invocation's deadline and stops at ``timeout_s``."""
    import time

    source = """
import oaf, struct, time
def run(item):
    channel = oaf._channel
    channel.sendall(struct.pack(">I", 1000))
    for _ in range(200):
        channel.sendall(b" ")
        time.sleep(0.1)
"""
    started = time.monotonic()
    result = await _run_code(lab, runner, source, [{}], timeout_s=2)
    assert [e.code for e in result.item_errors] == ["step.timeout"]
    assert time.monotonic() - started < 8


def test_the_log_stops_growing_at_its_bound() -> None:
    from oaf_box.coderunner.helper import MAX_LOG_BYTES
    from oaf_box.coderunner.sandbox import _Log

    log = _Log()
    for _ in range(10_000):
        log.write("x" * 1000)
    assert log.size <= MAX_LOG_BYTES
    assert len(log.parts) <= MAX_LOG_BYTES // 1000 + 1
    assert log.text().endswith("[log cut]")
