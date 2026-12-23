# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The workflow box's step executor (P4-4b): ``ExecutorLoop`` and the box entry ``run_workflow``.

``run_workflow(client)`` is what the box agent runs for a run of kind ``workflow`` (a workflow or a
quick agent). It builds the run's tool library and runs ``ExecutorLoop`` until M9 has no box step
for it. The executor never evaluates an expression (M9 resolved every setting) and listens on no
port.
"""

from collections.abc import Callable

from oaf_box.agent.client import BoxClient
from oaf_box.broker_access import DirectAccess
from oaf_box.executor.loop import MAX_STEPS, OUTPUT_PORT, SUPPORTED_KINDS, ExecutorLoop
from oaf_box.executor.packages import RunTools, StepLibrary
from oaf_box.executor.tools import AwaitingPerson, ItemFailed, StepTools, ToolRunnerLike
from oaf_box.library import BoxToolRunner
from oaf_box.tools import BuiltinToolRunner

__all__ = [
    "MAX_STEPS",
    "OUTPUT_PORT",
    "SUPPORTED_KINDS",
    "AwaitingPerson",
    "ExecutorLoop",
    "ItemFailed",
    "RunTools",
    "StepLibrary",
    "StepTools",
    "ToolRunnerLike",
    "box_tool_runner",
    "main",
    "run_workflow",
]


def box_tool_runner(client: BoxClient) -> RunTools:
    """The run's tool library: the built-in tools, with the broker token kept out of every result,
    and per step its own pin's package (mounted by the runner, M10) and its own routes (oaf-box#96).
    Nothing is prepared here and no route is known here: both come with a step.

    A tool child here is given the broker token itself (``DirectAccess``), not a lease of a proxy:
    this container listens on nothing (SPEC security rule 5), and no agent shell runs beside it,
    since the code container has its own PID namespace (ADR 0004). The engine harness, where the
    agent's shell does share the box, uses ``oaf_box.broker_proxy.BrokerProxy`` (oaf-engines#133).
    """
    broker_token = client.tokens.broker_token
    direct = DirectAccess()
    return StepLibrary(
        BoxToolRunner(
            builtins=BuiltinToolRunner(broker_token=broker_token, broker_access=direct),
            broker_token=broker_token,
            broker_access=direct,
            memory=client,
            files=client,
        )
    )


def main() -> int:
    """``oaf-executor``: the workflow box's executor container (UID 10001)."""
    import asyncio

    from oaf_box.agent.main import run_box

    return asyncio.run(run_box(run_workflow))


async def run_workflow(
    client: BoxClient, *, runner: Callable[[BoxClient], RunTools] = box_tool_runner
) -> None:
    await ExecutorLoop(client, runner(client)).run()
