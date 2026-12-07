# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``workflows.request_triggers`` (OpenAgenticFramework#657): a card bound to the published version
and to one direction, and the call made only for an approved, unused action that names the version
live now."""

from typing import Any

import pytest
from oaf_kernel.contracts.m08_workflows import triggers_request_digest

from oaf_box.assistant_tools import workflows
from tests.assistant_tools.test_tools import Box
from tests.assistant_tools.test_workflow_tools import _with_graph

TOOL = "workflows.request_triggers"
OPERATION = {True: "startWorkflowTriggers", False: "stopWorkflowTriggers"}


def _published(box: Box, version: int = 1) -> str:
    wf = _with_graph(box)
    box.api.workflows[wf].update(state="published", published_version=version)
    return wf


async def _approved(box: Box, wf: str, enabled: bool) -> str:
    asked = await box.run(TOOL, workflow_id=wf, enabled=enabled)
    assert asked.error is None, asked.error
    action_id: str = asked.output["action_id"]
    box.api.answer(action_id, "approve")
    return action_id


def _made(box: Box) -> list[Any]:
    return [r for r in box.api.requests if r.operation in OPERATION.values()]


@pytest.mark.parametrize("version", [1, 2, 17])
def test_the_digest_is_the_one_m08_requires(version: int) -> None:
    assert workflows.triggers_digest(version) == triggers_request_digest(version)


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_card_names_the_published_version_and_the_call_follows_it(enabled: bool) -> None:
    box = Box()
    wf = _published(box, 3)
    asked = await box.run(TOOL, workflow_id=wf, enabled=enabled, reason="the feed is quiet")
    assert asked.error is None, asked.error
    assert asked.output["status"] == "waiting_for_approval" and asked.output["version"] == 3
    action = box.api.actions[asked.output["action_id"]]
    assert action["kind"] == "assistant_change"
    assert "version 3" in action["subject"] and "version 3" in action["description"]
    assert "the feed is quiet" in action["description"]
    assert action["confirms"] == {
        "operation_id": OPERATION[enabled],
        "target_kind": "workflow",
        "target_id": wf,
        "revision": 1,
        "request_digest": triggers_request_digest(3),
    }
    assert not _made(box)
    open_ = await box.run(TOOL, workflow_id=wf, enabled=enabled, action_id=action["id"])
    assert open_.output["status"] == "waiting_for_approval" and not _made(box)
    box.api.answer(action["id"], "approve")
    done = await box.run(TOOL, workflow_id=wf, enabled=enabled, action_id=action["id"])
    assert done.error is None, done.error
    assert (done.output["status"], done.output["version"]) == ("done", 3)
    assert done.output["result"] == {"workflow_id": wf, "version": 3, "enabled": enabled, "on": 1}
    (call,) = _made(box)
    assert call.operation == OPERATION[enabled]
    assert call.body == {"version": 3, "approved_action_id": action["id"]}
    assert box.api.trigger_changes == [(wf, 3, enabled)]
    again = await box.run(TOOL, workflow_id=wf, enabled=enabled, action_id=action["id"])
    assert again.output["status"] == "already_used" and len(_made(box)) == 1


@pytest.mark.parametrize("enabled", [True, False])
async def test_an_approved_card_never_does_the_other_direction(enabled: bool) -> None:
    box = Box()
    wf = _published(box)
    action_id = await _approved(box, wf, enabled)
    other = await box.run(TOOL, workflow_id=wf, enabled=not enabled, action_id=action_id)
    assert other.error is not None and other.error.code == "tool.input_invalid"
    assert not _made(box)


async def test_another_workflows_card_another_runs_or_an_unbound_one_is_never_used() -> None:
    box = Box()
    wf = _published(box)
    other = _published(box)
    action_id = await _approved(box, other, True)
    wrong = await box.run(TOOL, workflow_id=wf, enabled=True, action_id=action_id)
    assert wrong.error is not None and wrong.error.code == "tool.input_invalid"
    mine = await _approved(box, wf, True)
    box.api.actions[mine]["created_by_run"] = "run_another"
    stolen = await box.run(TOOL, workflow_id=wf, enabled=True, action_id=mine)
    assert stolen.error is not None and stolen.error.code == "tool.input_invalid"
    bare = await _approved(box, wf, True)
    del box.api.actions[bare]["confirms"]["request_digest"]
    unbound = await box.run(TOOL, workflow_id=wf, enabled=True, action_id=bare)
    assert unbound.error is not None and unbound.error.code == "tool.input_invalid"
    published = await box.run("workflows.request_publish", workflow_id=_with_graph(box))
    box.api.answer(published.output["action_id"], "approve")
    cross = await box.run(
        TOOL, workflow_id=wf, enabled=True, action_id=published.output["action_id"]
    )
    assert cross.error is not None and cross.error.code == "tool.input_invalid"
    assert not _made(box)


async def test_a_publish_after_the_approval_makes_no_call() -> None:
    box = Box()
    wf = _published(box)
    action_id = await _approved(box, wf, False)
    box.api.workflows[wf]["published_version"] = 2
    refused = await box.run(TOOL, workflow_id=wf, enabled=False, action_id=action_id)
    assert refused.error is not None
    assert refused.error.code == "workflow.live_version_changed"
    assert "no trigger changed" in refused.error.message
    assert not _made(box)


@pytest.mark.parametrize("version", [None, 1])
async def test_a_workflow_that_is_not_published_gets_no_card(version: int | None) -> None:
    box = Box()
    wf = _with_graph(box)
    box.api.workflows[wf].update(published_version=version)  # stopped, or never published
    refused = await box.run(TOOL, workflow_id=wf, enabled=True)
    assert refused.error is not None and refused.error.code == "workflow.not_published"
    assert box.api.actions == {} and not _made(box)


@pytest.mark.parametrize(
    ("code", "says"),
    [
        ("workflow.live_version_changed", "no trigger changed"),
        ("workflow.not_published", "no trigger changed"),
        ("pending_action.changed_since_approval", "no trigger changed"),
        ("pending_action.not_approved", "no trigger changed"),
        ("trigger.schedule_invalid", "is not known from here"),
    ],
)
async def test_a_refused_call_is_made_once_and_says_what_is_known(code: str, says: str) -> None:
    box = Box()
    wf = _published(box)
    action_id = await _approved(box, wf, True)
    box.api.fail_next("startWorkflowTriggers", code)
    refused = await box.run(TOOL, workflow_id=wf, enabled=True, action_id=action_id)
    assert refused.error is not None and refused.error.code == code
    assert says in refused.error.message
    assert len(_made(box)) == 1 and box.api.trigger_changes == []


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_confirmed_call_answered_5xx_is_an_unknown_outcome(enabled: bool) -> None:
    """Not the refusal above (OpenAgenticFramework#629): the field and its code, so the ledger
    records it ``outcome_unknown`` rather than ``failed`` and never sends it again on its own."""
    box = Box()
    wf = _published(box)
    action_id = await _approved(box, wf, enabled)
    box.api.fail_next(OPERATION[enabled], "upstream.gone_quiet", status=503)
    lost = await box.run(TOOL, workflow_id=wf, enabled=enabled, action_id=action_id)
    assert lost.outcome_unknown is True
    assert lost.error is not None and lost.error.code == "tool.outcome_unknown"
    assert "may have saved this" in lost.error.message


async def test_a_rejected_card_makes_no_call() -> None:
    box = Box()
    wf = _published(box)
    asked = await box.run(TOOL, workflow_id=wf, enabled=True)
    box.api.answer(asked.output["action_id"], "reject")
    no = await box.run(TOOL, workflow_id=wf, enabled=True, action_id=asked.output["action_id"])
    assert no.output["status"] == "rejected" and not _made(box)
