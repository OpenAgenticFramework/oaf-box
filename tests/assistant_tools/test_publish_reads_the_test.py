# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A publish is asked for only once the draft's latest test run has ended and succeeded, and the
card says only what the platform read about that run (OpenAgenticFramework#750, reopened).

oaf/assistant 0.7.0 told the model, in the confirmed test run's ``note``, to read the result with
``runs.get`` before asking to publish. On the owner's tester (3 Dec 2026 09:07 PST, "Wikipedia
population table to CSV") it asked anyway, and the card said the test had succeeded before the
model had read it. A note the model can skip is not a rule. Now each publish tool reads the draft's
latest test run itself (``listRuns``), before it creates a card and again before the confirmed
publish, and refuses while that run has not ended or did not succeed. The card's description is
built from that read only: the publish tools take no ``reason`` any more.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_approved_at_creation import _target
from tests.assistant_tools.test_tools import Box

PUBLISH = ["agents.request_publish", "workflows.request_publish"]
TEST = {
    "agents.request_publish": "agents.request_test_run",
    "workflows.request_publish": "workflows.request_test_run",
}
KIND = {"agents.request_publish": "agent", "workflows.request_publish": "workflow"}
SUBJECT = {
    "agents.request_publish": "Publish this agent",
    "workflows.request_publish": "Publish this workflow",
}

#: Written out, not imported: the words the model reads are the expectation.
NOT_ENDED = (
    "No publish card was created: the latest test run of this draft ({run_id}) has not ended "
    "(status {status}). Read it with runs.get, with its run_id and wait_s 60, until ended is true, "
    "and tell the person its result. Ask to publish again only if it succeeded."
)
NOT_SUCCEEDED = (
    "No publish card was created: the latest test run of this draft ({run_id}) ended {status}. "
    "Read why with runs.events, fix the draft, test it again, and ask to publish only after a test "
    "succeeds."
)
NO_TEST_AGENT = (
    "No publish card was created: this agent has no test run. Ask for one with "
    "agents.request_test_run and read its result with runs.get. Ask to publish again only if it "
    "succeeded."
)
CONFIRM_NO_TEST_AGENT = (
    "Nothing was published, and the approval is still unused: this agent has no test run. Ask for "
    "one with agents.request_test_run and read its result with runs.get. If it succeeded, call "
    "this tool again with the same action_id."
)
NO_TEST = (
    "No publish card was created: this workflow has no test run. Ask for one with "
    "workflows.request_test_run, read its result with runs.get, and ask to publish only after it "
    "succeeds."
)
CONFIRM_NOT_ENDED = (
    "Nothing was published, and the approval is still unused: the latest test run of this draft "
    "({run_id}) has not ended (status {status}). Read it with runs.get, with its run_id and wait_s "
    "60, until ended is true, and tell the person its result. If it succeeded, call this tool "
    "again with the same action_id."
)
CONFIRM_NOT_SUCCEEDED = (
    "Nothing was published, and the approval is still unused: the latest test run of this draft "
    "({run_id}) ended {status}. Read why with runs.events, fix the draft, test it again, and ask "
    "to publish once more only after a test succeeds."
)


def _published(box: Box) -> list[str]:
    return [op for op in box.api.operations() if op in ("publishAgent", "publishWorkflow")]


def _cards(box: Box) -> list[dict[str, Any]]:
    return [
        a
        for a in box.api.actions.values()
        if (a["confirms"] or {}).get("operation_id") in ("publishAgent", "publishWorkflow")
    ]


@pytest.mark.parametrize("status", ["queued", "starting", "running", "waiting"])
@pytest.mark.parametrize("tool", PUBLISH)
async def test_no_card_while_the_latest_test_has_not_ended(tool: str, status: str) -> None:
    box = Box()
    target = _target(box, tool)
    target_id = next(iter(target.values()))
    run_id = box.api.add_run(KIND[tool], target_id, status=status)

    out = await box.run(tool, **target)

    assert out.error is None, out.error
    assert out.output == {
        "status": "test_not_passed",
        "test_run": {"run_id": run_id, "status": status},
        "note": NOT_ENDED.format(run_id=run_id, status=status),
    }
    assert _cards(box) == []
    assert "createPendingAction" not in box.api.operations()


@pytest.mark.parametrize("status", ["failed", "cancelled", "timed_out"])
@pytest.mark.parametrize("tool", PUBLISH)
async def test_no_card_when_the_latest_test_did_not_succeed(tool: str, status: str) -> None:
    box = Box()
    target = _target(box, tool)
    target_id = next(iter(target.values()))
    # An earlier test that succeeded does not stand in for the latest one.
    box.api.add_run(KIND[tool], target_id, status="succeeded")
    run_id = box.api.add_run(KIND[tool], target_id, status=status)

    out = await box.run(tool, **target)

    assert out.error is None, out.error
    assert out.output == {
        "status": "test_not_passed",
        "test_run": {"run_id": run_id, "status": status, "ended_at": "2026-12-03T17:01:00Z"},
        "note": NOT_SUCCEEDED.format(run_id=run_id, status=status),
    }
    assert _cards(box) == []


async def test_no_card_for_a_workflow_with_no_test_run() -> None:
    box = Box()
    workflow_id = box.api.add_workflow(tested=False)

    out = await box.run("workflows.request_publish", workflow_id=workflow_id)

    assert out.error is None, out.error
    assert out.output == {"status": "test_not_passed", "note": NO_TEST}
    assert _cards(box) == []


@pytest.mark.parametrize("tool", PUBLISH)
async def test_the_card_says_only_what_the_platform_read_about_the_test(tool: str) -> None:
    box = Box()
    target = _target(box, tool)
    target_id = next(iter(target.values()))
    run_id = box.api.add_run(KIND[tool], target_id, status="succeeded")

    out = await box.run(tool, **target)

    assert out.error is None, out.error
    assert out.output["status"] == "waiting_for_approval"
    assert out.output["test_run"] == {
        "run_id": run_id,
        "status": "succeeded",
        "ended_at": "2026-12-03T17:01:00Z",
    }
    [card] = _cards(box)
    revision = out.output["revision"]
    assert card["description"] == (
        f"{SUBJECT[tool]} at revision {revision}.\n\n"
        f"Latest test run: {run_id}, succeeded, ended 2026-12-03T17:01:00Z."
    )


@pytest.mark.parametrize("mode", ["build_agent", "change_agent", "onboarding", "explain", None])
async def test_no_card_for_an_agent_with_no_test_run(mode: str | None) -> None:
    """OpenAgenticFramework#68: the first real run would be its test. A mode the input does not
    name asks for the test too."""
    box = Box(mode)
    target = _target(box, "agents.request_publish", tested=False)
    # A published run and a step's run inside a workflow test are not the agent's own test.
    agent_id = target["agent_id"]
    box.api.add_run("agent", agent_id, status="succeeded", test=False)
    box.api.add_run("agent", agent_id, status="succeeded", parent_run_id="run_parent")

    out = await box.run("agents.request_publish", **target)

    assert out.error is None, out.error
    assert out.output == {"status": "test_not_passed", "note": NO_TEST_AGENT}
    assert _cards(box) == []


async def test_an_approval_does_not_publish_an_agent_with_no_test_run() -> None:
    """A card made while no test was asked for (an earlier release's) is held to the same rule,
    and its approval still works once a test succeeds."""
    box = Box("build_workflow")
    target = _target(box, "agents.request_publish", tested=False)
    card = await box.run("agents.request_publish", **target)
    action_id = card.output["action_id"]
    box.api.answer(action_id, "approve")
    box.executor._mode = "build_agent"

    refused = await box.run("agents.request_publish", **target, action_id=action_id)

    assert refused.output == {
        "status": "test_not_passed",
        "action_id": action_id,
        "note": CONFIRM_NO_TEST_AGENT,
    }
    assert _published(box) == []
    box.api.add_run("agent", target["agent_id"], status="succeeded")
    done = await box.run("agents.request_publish", **target, action_id=action_id)
    assert done.output["status"] == "done", done.output


@pytest.mark.parametrize("mode", ["build_workflow", "change_workflow"])
async def test_a_workflows_untested_helper_agent_gets_a_card_that_says_so(mode: str) -> None:
    """A workflow build publishes its agent before the workflow's test can run it: there is no
    result to misquote, and the card says there is none."""
    box = Box(mode)
    target = _target(box, "agents.request_publish", tested=False)

    out = await box.run("agents.request_publish", **target)

    assert out.error is None, out.error
    assert out.output["status"] == "waiting_for_approval"
    assert "test_run" not in out.output
    [card] = _cards(box)
    assert card["description"] == (
        f"Publish this agent at revision {out.output['revision']}.\n\nLatest test run: none."
    )


@pytest.mark.parametrize("tool", PUBLISH)
async def test_a_publish_takes_no_reason_from_the_model(tool: str) -> None:
    box = Box()
    target = _target(box, tool)
    target_id = next(iter(target.values()))
    box.api.add_run(KIND[tool], target_id, status="succeeded")

    out = await box.run(tool, **target, reason="The test run passed: 60 books.")

    assert out.error is not None
    assert out.error.code == "tool.input_invalid"
    assert _cards(box) == []


@pytest.mark.parametrize("tool", PUBLISH)
async def test_the_latest_draft_test_is_found_past_other_runs(tool: str) -> None:
    """Published runs, and a step's run inside a workflow test (it has a parent), are not the
    draft's test, however new; the draft's test is found on a later page."""
    box = Box()
    target = _target(box, tool)
    target_id = next(iter(target.values()))
    run_id = box.api.add_run(KIND[tool], target_id, status="running")
    for _ in range(250):
        box.api.add_run(KIND[tool], target_id, status="succeeded", test=False)
    box.api.add_run(KIND[tool], target_id, status="succeeded", parent_run_id="run_parent")

    out = await box.run(tool, **target)

    assert out.output["status"] == "test_not_passed", out.output
    assert out.output["test_run"] == {"run_id": run_id, "status": "running"}
    listed = [r for r in box.api.requests if r.operation == "listRuns"]
    assert [r.query.get("cursor") for r in listed] == [None, "200"]
    assert {r.query[f"{KIND[tool]}_id"] for r in listed} == {target_id}


@pytest.mark.parametrize("tool", PUBLISH)
async def test_the_whole_order_test_read_then_publish(tool: str) -> None:
    """Driven the way the model goes: ask for the test, ask to publish while it runs (refused),
    read it, ask again (a card), and the approved card publishes."""
    box = Box()
    box.api.test_run_status = "running"
    target = _target(box, tool)
    test_args = {"input": {}}
    asked = await box.run(TEST[tool], **target, **test_args)
    box.api.answer(asked.output["action_id"], "approve")
    started = await box.run(TEST[tool], **target, **test_args, action_id=asked.output["action_id"])
    assert started.output["status"] == "done", started.output
    run_id = started.output["result"]["run_id"]

    early = await box.run(tool, **target)
    assert early.output["status"] == "test_not_passed"
    assert early.output["test_run"] == {"run_id": run_id, "status": "running"}
    assert _cards(box) == []

    box.api.set_run_status(run_id, "succeeded")
    card = await box.run(tool, **target)
    assert card.output["status"] == "waiting_for_approval", card.output
    box.api.answer(card.output["action_id"], "approve")
    done = await box.run(tool, **target, action_id=card.output["action_id"])
    assert done.output["status"] == "done", done.output
    assert len(_published(box)) == 1


@pytest.mark.parametrize(
    ("status", "expected"),
    [("running", CONFIRM_NOT_ENDED), ("failed", CONFIRM_NOT_SUCCEEDED)],
)
@pytest.mark.parametrize("tool", PUBLISH)
async def test_a_newer_test_stops_the_confirmed_publish_and_keeps_the_approval(
    tool: str, status: str, expected: str
) -> None:
    box = Box()
    target = _target(box, tool)
    target_id = next(iter(target.values()))
    box.api.add_run(KIND[tool], target_id, status="succeeded")
    card = await box.run(tool, **target)
    action_id = card.output["action_id"]
    box.api.answer(action_id, "approve")
    newer = box.api.add_run(KIND[tool], target_id, status=status)

    refused = await box.run(tool, **target, action_id=action_id)

    assert refused.error is None, refused.error
    assert refused.output["status"] == "test_not_passed"
    assert refused.output["action_id"] == action_id
    assert refused.output["note"] == expected.format(run_id=newer, status=status)
    assert _published(box) == []
    assert box.api.actions[action_id]["used_at"] is None

    # Once that test succeeds, the same approval publishes.
    box.api.set_run_status(newer, "succeeded")
    done = await box.run(tool, **target, action_id=action_id)
    assert done.output["status"] == "done", done.output
    assert len(_published(box)) == 1


TOO_FAR = (
    "No publish card was created: the latest test run of this draft is not among its newest 1000 "
    "runs, so its result could not be read. Ask for a test run, read its result with runs.get, "
    "and ask to publish only after it succeeds."
)


@pytest.mark.parametrize("tool", PUBLISH)
async def test_a_test_past_the_pages_read_is_never_read_as_no_test(tool: str) -> None:
    """Looking no further than 5 pages is not finding nothing: an agent with a failed test behind
    1000 newer runs gets no card saying "none"."""
    box = Box()
    target = _target(box, tool)
    target_id = next(iter(target.values()))
    box.api.add_run(KIND[tool], target_id, status="failed")
    for _ in range(1000):
        box.api.add_run(KIND[tool], target_id, status="succeeded", test=False)

    out = await box.run(tool, **target)

    assert out.error is None, out.error
    assert out.output == {"status": "test_not_passed", "note": TOO_FAR}
    assert _cards(box) == []
    assert len([r for r in box.api.requests if r.operation == "listRuns"]) == 5
