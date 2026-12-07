# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""While a child the box starts is running, no process the shell can read holds the broker token.

oaf-engines#133. The agent's shell runs as the box's user, so it can read ``/proc/<pid>/environ``
and ``cmdline`` of every process the box starts. Here a separate program of the same user
(``tests/proc_probe.py``) does exactly that **while the child is still running**:

* a package tool with a route, held mid-call until the probe has looked;
* ``git push`` of ``git.open_pull_request``, held by the fake broker inside the receive-pack
  request.

It sweeps every process it can read for the planted broker token. Under ``BrokerProxy`` it must
find it nowhere, and it must have read the child itself (its environment holds the lease's
settings). The control is the same probe against the same child given ``DirectAccess``, which is
what ``main`` did for every caller: there the probe finds the token in the child, which shows it
can see a leak.
"""

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m05_tools import ToolCall
from oaf_kernel.fakes.m10_broker import UpstreamRequest

from oaf_box.broker_access import BrokerAccess, DirectAccess
from oaf_box.tools import BuiltinToolRunner
from tests.leases import proxy
from tests.library.conftest import BROKER_TOKEN, Lab
from tests.library.packages import tool
from tests.support import RECEIVE_PACK, Forge, forge

PROBE = Path(__file__).parent.parent / "proc_probe.py"
HOLD = tool("acme.hold", connection_kind="github_token")
ROUTE = "conn_mine.github_api"


def probe(secret: str) -> dict[str, Any]:
    """Run the probe as its own process; the secret goes on stdin and is never printed."""
    done = subprocess.run(
        [sys.executable, "-I", str(PROBE)],
        input=secret,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    result: dict[str, Any] = json.loads(done.stdout)
    return result


def _accesses() -> list[Any]:
    return [
        pytest.param(proxy, False, id="proxy"),
        pytest.param(DirectAccess, True, id="control-direct"),
    ]


@pytest.mark.parametrize(("access", "leaks"), _accesses())
async def test_a_running_package_tool_shows_no_broker_token(
    lab: Lab, tmp_path: Path, access: Any, leaks: bool
) -> None:
    runner = lab.runner(
        broker_access=access(),
        routes={ROUTE: f"http://127.0.0.1:9/c/{ROUTE}"},
        tool_routes={"acme.hold": [ROUTE]},
    )
    built = lab.build([HOLD], {"acme.hold": "acme_tools:hold"})
    await runner.prepare_box([lab.mount(built)], lab.trust)
    record, release = tmp_path / "pid", tmp_path / "release"
    call = ToolCall(
        tool_id="acme.hold",
        schema_version=1,
        input={"record": str(record), "release": str(release), "seconds": 60},
    )
    running = asyncio.create_task(runner.execute(call))
    try:
        for _ in range(1500):
            if record.exists() or running.done():
                break
            await asyncio.sleep(0.02)
        assert record.exists(), "the tool never started"
        pid = record.read_text()
        live_during = proxy().live_leases()
        seen = await asyncio.to_thread(probe, BROKER_TOKEN)
    finally:
        release.touch()
    result = await running
    assert result.error is None and result.output == {"text": "released"}, result
    # The probe read the tool itself while it ran: its environment holds the route and a token.
    assert pid in seen["keys"], "the probe could not read the running tool"
    assert {"OAF_BROKER_TOKEN", "OAF_ROUTE_CONN_MINE_GITHUB_API"} <= set(seen["keys"][pid])
    if leaks:
        assert int(pid) in seen["found"]  # the control: the probe sees a token that is there
    else:
        assert seen["found"] == []
        assert (live_during, proxy().live_leases()) == (1, 0)  # live for the call, then ended


@pytest.fixture
def made(tmp_path: Path) -> Any:
    with forge(tmp_path) as f:
        yield f


@pytest.mark.parametrize(("access", "leaks"), _accesses())
async def test_a_running_git_push_shows_no_broker_token(
    made: Forge, access: Any, leaks: bool
) -> None:
    broker_access: BrokerAccess = access()
    runner = BuiltinToolRunner(
        checkout=made.checkout,
        git=made.binding(),
        broker_token=made.broker_token,
        broker_access=broker_access,
    )
    (made.checkout / "x.md").write_text("x\n")
    seen: list[dict[str, Any]] = []
    live: list[int] = []
    lock = threading.Lock()

    def look_while_git_waits(request: UpstreamRequest) -> None:
        # The broker is about to forward the pack: git is blocked waiting for this answer.
        if request.method == "POST" and request.path == RECEIVE_PACK:
            with lock:
                if not seen:
                    live.append(proxy().live_leases())
                    seen.append(probe(made.broker_token.get_secret_value()))

    made.before_upstream.append(look_while_git_waits)
    call = ToolCall(tool_id="git.open_pull_request", schema_version=1, input={"title": "T"})
    result = await runner.execute(call)
    assert result.output is not None and result.output["created"] is True, result
    (looked,) = seen
    # The probe read the git push itself (and git's HTTP helper), mid-request.
    pushing = [pid for pid, keys in looked["keys"].items() if "GIT_CONFIG_KEY_0" in keys]
    assert pushing, "the probe saw no git command carrying a lease"
    if leaks:
        assert set(looked["found"]) & {int(p) for p in pushing}
    else:
        assert looked["found"] == []
        assert (live, proxy().live_leases()) == ([1], 0)  # live during the push, then ended
