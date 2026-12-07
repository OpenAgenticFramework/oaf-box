# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``reconcile``: run the manifest's named reconcile tool; fail closed to ``unknown``."""

from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m05_tools import ToolCall
from oaf_kernel.errors import ApiError

from oaf_box.tools import BuiltinToolRunner
from tests.library.conftest import Lab


def _send(answer: Any) -> ToolCall:
    return ToolCall(
        tool_id="acme.send", schema_version=1, input={"answer": answer}, idempotency_key="idem-9"
    )


async def _code(awaitable: Any) -> str | None:
    try:
        await awaitable
    except ApiError as refused:
        return refused.code
    return None


async def test_reconcile_raises_no_reconcile_when_manifest_names_none(
    lab: Lab, tmp_path: Path
) -> None:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    runner = await lab.prepared(builtins=BuiltinToolRunner(checkout=checkout))
    echo = ToolCall(tool_id="acme.echo", schema_version=1, input={})
    assert await _code(runner.reconcile(echo)) == "tool.no_reconcile"
    builtin = ToolCall(tool_id="git.open_pull_request", schema_version=1, input={})
    assert await _code(runner.reconcile(builtin)) == "tool.no_reconcile"
    missing = ToolCall(tool_id="acme.nothing", schema_version=1, input={})
    assert await _code(runner.reconcile(missing)) == "tool.not_found"


async def test_done_carries_the_result_valid_against_the_tools_output_schema(lab: Lab) -> None:
    runner = await lab.prepared()
    outcome = await runner.reconcile(_send({"outcome": "done", "result": {"id": "sent-1"}}))
    assert outcome.outcome == "done" and outcome.result is not None
    assert outcome.result.output == {"id": "sent-1"}


@pytest.mark.parametrize("answer", [{"outcome": "not_done"}, {"outcome": "unknown"}])
async def test_not_done_and_unknown_pass_through(lab: Lab, answer: dict[str, str]) -> None:
    runner = await lab.prepared()
    outcome = await runner.reconcile(_send(answer))
    assert (outcome.outcome, outcome.result) == (answer["outcome"], None)


@pytest.mark.parametrize(
    "answer",
    [
        {"outcome": "done"},  # no result
        {"outcome": "done", "result": {"no_id": True}},  # breaks send's output schema
        {"outcome": "maybe"},
        {"something": "else"},
    ],
)
async def test_anything_else_is_unknown(lab: Lab, answer: dict[str, Any]) -> None:
    runner = await lab.prepared()
    assert (await runner.reconcile(_send(answer))).outcome == "unknown"


async def test_a_reconcile_result_is_scrubbed(lab: Lab) -> None:
    from oaf_kernel.redaction import REDACTED

    from tests.library.conftest import BROKER_TOKEN

    runner = await lab.prepared()
    outcome = await runner.reconcile(_send({"outcome": "done", "result": {"id": BROKER_TOKEN}}))
    assert outcome.result is not None and outcome.result.output == {"id": REDACTED}


async def test_a_reconcile_result_is_untrusted_when_its_checker_reaches_outside(lab: Lab) -> None:
    """``acme.send_quiet`` declares no way out; its checker declares hosts."""
    runner = await lab.prepared()
    answer = {"outcome": "done", "result": {"id": "x"}}
    call = ToolCall(tool_id="acme.send_quiet", schema_version=1, input={"answer": answer})
    outcome = await runner.reconcile(call)
    assert outcome.result is not None and outcome.result.untrusted is True
    done = await runner.reconcile(_send({"outcome": "done", "result": {"id": "y"}}))
    assert done.result is not None and done.result.untrusted is False  # the control
