# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``runs.get`` waits for a run to end (OpenAgenticFramework#741, 3 Dec 2026).

On the beta tester a workflow's test run took 27 s. The assistant read it with ``runs.get`` and
``runs.events`` nine times, each answered at once, and ended its turn five seconds before the run
succeeded, telling the person it had not seen the result. Nothing let it wait. ``runs.get`` now
takes ``wait_s``: the tool reads the run again every few seconds until it has ended or the wait is
over, and says which with ``ended``.
"""

from typing import Any

import pytest

from oaf_box.assistant_tools import runs
from tests.assistant_tools.test_tools import Box, _descriptors

RUN = "run_01a23a088d857a8082bdb393b7586819"


class Clock:
    """The tool's clock and sleep: a sleep moves the clock and is recorded, and takes no time."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    planted = Clock()
    monkeypatch.setattr(runs, "_clock", planted.clock)
    monkeypatch.setattr(runs, "_sleep", planted.sleep)
    return planted


@pytest.fixture
def box() -> Box:
    return Box()


def _reads(box: Box) -> int:
    return len([r for r in box.api.requests if r.operation == "getRun"])


async def test_a_wait_answers_when_the_run_ends(box: Box, clock: Clock) -> None:
    """The tester's case: running, still running, then succeeded, inside one call."""
    box.api.run_statuses[RUN] = ["running", "waiting", "succeeded"]
    answer = await box.run("runs.get", run_id=RUN, wait_s=60)
    assert answer.error is None
    assert answer.output == {"run": {"id": RUN, "status": "succeeded"}, "ended": True}
    assert _reads(box) == 3
    assert clock.sleeps == [3.0, 3.0]


async def test_a_run_that_does_not_end_in_the_wait_answers_ended_false(
    box: Box, clock: Clock
) -> None:
    box.api.run_statuses[RUN] = ["running"]
    answer = await box.run("runs.get", run_id=RUN, wait_s=7)
    assert answer.error is None
    assert answer.output == {"run": {"id": RUN, "status": "running"}, "ended": False}
    # Read at 0, 3 and 6 s, then once more at 7 s, the end of the wait: never past it.
    assert clock.sleeps == [3.0, 3.0, 1.0]
    assert _reads(box) == 4


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled", "timed_out"])
async def test_an_ended_run_is_answered_at_once(box: Box, clock: Clock, status: str) -> None:
    box.api.run_statuses[RUN] = [status]
    answer = await box.run("runs.get", run_id=RUN, wait_s=60)
    assert answer.output == {"run": {"id": RUN, "status": status}, "ended": True}
    assert clock.sleeps == []


async def test_without_wait_s_a_read_is_one_read_as_before(box: Box, clock: Clock) -> None:
    box.api.run_statuses[RUN] = ["running", "succeeded"]
    answer = await box.run("runs.get", run_id=RUN)
    assert answer.output == {"run": {"id": RUN, "status": "running"}}
    assert (_reads(box), clock.sleeps) == (1, [])


@pytest.mark.parametrize("args", [{"run_id": RUN, "wait_s": 61}, {"run_id": RUN, "wait_s": 0}])
async def test_a_wait_outside_its_bounds_is_refused_before_any_request(
    box: Box, clock: Clock, args: dict[str, Any]
) -> None:
    refused = await box.run("runs.get", **args)
    assert refused.error is not None and refused.error.code == "tool.input_invalid"
    assert box.api.requests == []


async def test_a_wait_without_a_run_is_refused(box: Box, clock: Clock) -> None:
    refused = await box.run("runs.get", status="running", wait_s=30)
    assert refused.error is not None and refused.error.code == "tool.input_invalid"
    assert str(refused.error.message) == "wait_s waits for one run: give its run_id"
    assert box.api.requests == []


def test_the_wait_is_described_where_the_model_reads_it() -> None:
    descriptor = next(d for d in _descriptors() if d.tool_id == "runs.get")
    assert descriptor.schema_version == 4
    assert descriptor.input_schema["properties"]["wait_s"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 60,
        "description": (
            "Wait up to this many seconds for the run to end before answering; the answer's "
            "ended says whether it has. Use it after starting a test run, instead of reading the "
            "run again and again."
        ),
    }
    assert descriptor.description == (
        "Reads one run, or lists runs of an agent, a workflow or by status. With run_id and "
        "wait_s it waits for the run to end, up to wait_s seconds, and answers ended true once it "
        "has: after a test run request answers done, call it with that answer's run_id and wait_s "
        "60 until ended is true, and tell the person the result in the same turn. With agent_id "
        "or workflow_id and wait_s instead of run_id, it waits for that draft's latest test run. "
        "Why a run failed, with the tool's code, is in its run.step.failed or run.engine.failed "
        "event: read it with runs.events."
    )
