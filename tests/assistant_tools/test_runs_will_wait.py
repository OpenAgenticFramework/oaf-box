# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A workflow that runs by itself is not published to wait on every run without the person being
told and asked first (OpenAgenticFramework#788).

On the assistant bench (task ``feed_keyword_alert``, 4 Dec 2026) the assistant published a feed
workflow whose post step was an agent with ``http.request``. Every triggered run then stopped on a
``tool_approval`` nobody was there to give, and nothing had said so: the build's own rule approved
the publish card at creation, so no person even saw a card.

So ``workflows.request_publish`` reads the draft before it creates a card. With an unattended
trigger (schedule, watcher, webhook, email) and a step whose call will wait -- an agent step whose
agent has a tool that changes something without both ``approval_off`` and
``safe_after_untrusted`` (a triggered run has read outside content, so ``approval_off`` alone still
waits), or whose agent has unpublished changes; a ``tool.call`` or ``output.message`` step the
same -- it answers ``runs_will_wait`` and creates no card, until it is called with
``runs_wait_accepted`` = that answer's ``accept_with`` after the person answered: a fingerprint of
the revision and the waits, so a first call cannot skip the question and a changed draft is asked
about again. The card then says it too.
"""

from typing import Any

import pytest
from oaf_kernel.workflows.node_kinds import FIXED_TOOLS

from oaf_box.assistant_tools import workflows
from tests.assistant_tools.test_tools import SCHEMA, Box

#: Written out, not imported: the words the model reads are the expectation.
NOTE = (
    "No publish card was created. This workflow runs by itself ({triggers}), so nobody is there "
    "when it runs, and every run it starts has read outside content: each step below will stop "
    "and wait for a person to approve it, on every run. Tell the person that plainly now, before "
    "anything is published, name each step and tool, and ask them to choose. Either they make the "
    "calls run on their own (each item's fix says how; you cannot do it for an agent's tool, only "
    "a person can), and you ask to publish once they say it is done; or they want it published "
    "anyway, knowing every run waits for them, and only then you call this tool again with "
    "runs_wait_accepted set to this answer's accept_with."
)
AGENT_FIX = (
    'open the agent "{agent}", and on its AI & Tools tab, under Tools, for {tool}, turn off "Ask '
    'before running" and turn on "Safe after untrusted input", then publish the agent'
)
UNPUBLISHED_FIX = (
    'the agent "{agent}" has changes that are not published, and this workflow runs its published '
    "version: publish the agent, then ask again"
)
STEP_FIX = (
    "set approval_off and safe_after_untrusted to true on step {step} (tell the person you will, "
    "and why)"
)
UNREADABLE = "it could not be read whether {tool} changes something, so it is taken to wait"


#: A well-formed fingerprint no answer gave.
FAKE_FINGERPRINT = "sha256:" + "0" * 64


def _node(node_id: str, slug: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"id": node_id, "kind": {"slug": slug, "version": 1}, "settings": settings or {}}


def _workflow(box: Box, trigger: str, *steps: dict[str, Any]) -> str:
    nodes = [_node("start", trigger), *steps]
    edges = [
        {"from_node": a["id"], "from_port": "main", "to_node": b["id"], "to_port": "main"}
        for a, b in zip(nodes, nodes[1:], strict=False)
    ]
    return box.api.add_workflow("HN alerts", graph={"nodes": nodes, "edges": edges})


def _poster(box: Box, *, approval_off: bool = False, safe: bool = False, **fields: Any) -> str:
    box.api.tool_effects["http.request"] = "write_act"
    tool = {
        "tool_id": "http.request",
        "schema_version": 2,
        "approval_off": approval_off,
        "safe_after_untrusted": safe,
    }
    fields.setdefault("current_version", 1)
    fields.setdefault("unpublished_changes", False)
    return box.api.add_agent("HN poster", tools=[tool], **fields)


def _cards(box: Box) -> list[dict[str, Any]]:
    return [
        a
        for a in box.api.actions.values()
        if (a["confirms"] or {}).get("operation_id") == "publishWorkflow"
    ]


async def _ask(box: Box, workflow_id: str, **args: Any) -> Any:
    out = await box.run("workflows.request_publish", workflow_id=workflow_id, **args)
    assert out.error is None, out.error
    return out.output


def test_the_tool_is_at_schema_version_3_or_later() -> None:
    assert SCHEMA["workflows.request_publish"] >= 3


@pytest.mark.parametrize(
    "trigger", ["trigger.watcher", "trigger.schedule", "trigger.webhook", "trigger.email"]
)
async def test_an_agent_step_that_will_wait_gets_no_card_and_says_why(trigger: str) -> None:
    box = Box()
    agent_id = _poster(box)
    workflow_id = _workflow(box, trigger, _node("post", "agent.published", {"agent_id": agent_id}))

    out = await _ask(box, workflow_id)

    assert out.pop("accept_with").startswith("sha256:")
    assert out == {
        "status": "runs_will_wait",
        "waits": [
            {
                "step": "post",
                "tool": "http.request",
                "agent_id": agent_id,
                "fix": AGENT_FIX.format(agent="HN poster", tool="http.request"),
            }
        ],
        "note": NOTE.format(triggers=trigger),
    }
    assert _cards(box) == []
    assert "createPendingAction" not in box.api.operations()


async def test_the_build_waiver_does_not_skip_the_question() -> None:
    """The bench's case: the card would be approved at creation and nobody would see it."""
    box = Box()
    box.api.approve_at_creation = True
    agent_id = _poster(box)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )

    out = await _ask(box, workflow_id)

    assert out["status"] == "runs_will_wait"
    assert _cards(box) == []


async def test_approval_off_alone_still_waits() -> None:
    box = Box()
    agent_id = _poster(box, approval_off=True)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )

    assert (await _ask(box, workflow_id))["status"] == "runs_will_wait"


async def test_both_settings_on_a_published_agent_does_not_wait() -> None:
    box = Box()
    agent_id = _poster(box, approval_off=True, safe=True)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )

    out = await _ask(box, workflow_id)

    assert out["status"] == "waiting_for_approval"
    [card] = _cards(box)
    assert "Every run" not in card["description"]


async def test_a_child_agent_that_will_wait_is_found_through_its_parent() -> None:
    """A parent with no tool of its own whose child agent posts: its run is untrusted too."""
    box = Box()
    child = _poster(box)
    parent = box.api.add_agent(
        "Coordinator", tools=[], child_agents=[child], current_version=1, unpublished_changes=False
    )
    workflow_id = _workflow(
        box, "trigger.watcher", _node("work", "agent.published", {"agent_id": parent})
    )

    out = await _ask(box, workflow_id)

    assert out["waits"] == [
        {
            "step": "work",
            "tool": "http.request",
            "agent_id": child,
            "fix": AGENT_FIX.format(agent="HN poster", tool="http.request"),
        }
    ]
    assert _cards(box) == []


async def test_a_subworkflow_step_that_will_wait_is_found_in_the_called_workflow() -> None:
    box = Box()
    box.api.tool_effects["http.request"] = "write_act"
    called = box.api.add_workflow(
        "Poster",
        tested=False,
        state="published",
        unpublished_changes=False,
        graph={
            "nodes": [
                _node("in", "trigger.workflow"),
                _node("post", "tool.call", {"tool": {"tool_id": "http.request"}}),
            ],
            "edges": [],
        },
    )
    workflow_id = _workflow(
        box, "trigger.schedule", _node("call", "logic.subworkflow", {"workflow_id": called})
    )

    out = await _ask(box, workflow_id)

    assert out["waits"] == [
        {"step": "call/post", "tool": "http.request", "fix": STEP_FIX.format(step="call/post")}
    ]


@pytest.mark.parametrize(
    "fields",
    [{"state": "draft"}, {"state": "published", "unpublished_changes": True}],
)
async def test_a_subworkflow_whose_draft_is_not_what_runs_is_taken_to_wait(
    fields: dict[str, Any],
) -> None:
    """M08 runs the called workflow's published version: its draft's settings say nothing."""
    box = Box()
    box.api.tool_effects["http.request"] = "write_act"
    safe = {"tool": {"tool_id": "http.request"}, "approval_off": True, "safe_after_untrusted": True}
    called = box.api.add_workflow(
        "Poster",
        tested=False,
        graph={"nodes": [_node("post", "tool.call", safe)], "edges": []},
        **fields,
    )
    workflow_id = _workflow(
        box, "trigger.schedule", _node("call", "logic.subworkflow", {"workflow_id": called})
    )

    out = await _ask(box, workflow_id)

    assert out["waits"] == [
        {
            "step": "call",
            "fix": 'the workflow "Poster" it calls has changes that are not published, and this '
            "step runs its published version: publish that workflow, then ask again",
        }
    ]


async def test_agents_that_use_each_other_are_read_once() -> None:
    box = Box()
    a = _poster(box)
    b = box.api.add_agent(
        "Other", tools=[], child_agents=[a], current_version=1, unpublished_changes=False
    )
    box.api.agents[a]["child_agents"] = [b]
    workflow_id = _workflow(
        box, "trigger.watcher", _node("work", "agent.published", {"agent_id": a})
    )

    out = await _ask(box, workflow_id)

    assert [w.get("tool") for w in out["waits"]] == ["http.request"]
    assert box.api.operations().count("getAgent") == 2


async def test_a_subworkflow_that_cannot_be_read_is_taken_to_wait() -> None:
    box = Box()
    workflow_id = _workflow(
        box, "trigger.schedule", _node("call", "logic.subworkflow", {"workflow_id": "wf_gone"})
    )

    out = await _ask(box, workflow_id)

    assert out["waits"] == [
        {"step": "call", "fix": "its workflow wf_gone could not be read, so it is taken to wait"}
    ]


async def test_an_output_message_step_always_waits() -> None:
    box = Box()
    box.api.tool_effects["email.send"] = "write_act"
    step = _node(
        "mail",
        "output.message",
        {"tool": {"tool_id": "email.send"}, "to": "a@example.com", "subject": "s", "body": "b"},
    )
    workflow_id = _workflow(box, "trigger.schedule", step)

    out = await _ask(box, workflow_id)

    [wait] = out["waits"]
    assert (wait["step"], wait["tool"]) == ("mail", "email.send")
    assert wait["fix"].startswith("an output.message step always asks")


async def test_an_agent_with_unpublished_changes_is_taken_to_wait() -> None:
    """The workflow pins the agent's published version, which the draft read does not show."""
    box = Box()
    agent_id = _poster(box, approval_off=True, safe=True, unpublished_changes=True)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )

    out = await _ask(box, workflow_id)

    assert out["status"] == "runs_will_wait"
    assert out["waits"] == [
        {
            "step": "post",
            "agent_id": agent_id,
            "fix": UNPUBLISHED_FIX.format(agent="HN poster"),
        }
    ]


async def test_a_read_tool_never_waits() -> None:
    box = Box()
    box.api.tool_effects["http.get"] = "read"
    agent_id = box.api.add_agent(
        "Reader",
        tools=[{"tool_id": "http.get", "schema_version": 1}],
        current_version=1,
        unpublished_changes=False,
    )
    workflow_id = _workflow(
        box, "trigger.schedule", _node("read", "agent.published", {"agent_id": agent_id})
    )

    assert (await _ask(box, workflow_id))["status"] == "waiting_for_approval"


async def test_a_tool_whose_effect_cannot_be_read_is_taken_to_wait() -> None:
    box = Box()
    agent_id = box.api.add_agent(
        "Mystery",
        tools=[{"tool_id": "acme.thing", "schema_version": 1}],
        current_version=1,
        unpublished_changes=False,
    )
    workflow_id = _workflow(
        box, "trigger.schedule", _node("do", "agent.published", {"agent_id": agent_id})
    )

    out = await _ask(box, workflow_id)

    assert out["status"] == "runs_will_wait"
    [wait] = out["waits"]
    assert wait["tool"] == "acme.thing"
    assert wait["fix"].startswith(UNREADABLE.format(tool="acme.thing"))


async def test_a_workflow_a_person_starts_is_not_asked_about() -> None:
    """A manual or form start has a person there; this check is for unattended runs only."""
    box = Box()
    agent_id = _poster(box)
    workflow_id = _workflow(
        box, "trigger.manual", _node("post", "agent.published", {"agent_id": agent_id})
    )

    assert (await _ask(box, workflow_id))["status"] == "waiting_for_approval"


@pytest.mark.parametrize(
    ("settings", "waits"),
    [
        ({}, True),
        ({"approval_off": True}, True),
        ({"approval_off": True, "safe_after_untrusted": True}, False),
    ],
)
async def test_a_tool_call_step_waits_unless_both_settings_are_on(
    settings: dict[str, Any], waits: bool
) -> None:
    box = Box()
    box.api.tool_effects["http.request"] = "write_act"
    step = _node(
        "post",
        "tool.call",
        {
            "tool": {"tool_id": "http.request", "schema_version": 2},
            "connection_id": "conn_1",
            "args": {"fields": {"method": "'POST'", "path": "'/hook'"}},
            **settings,
        },
    )
    workflow_id = _workflow(box, "trigger.watcher", step)

    out = await _ask(box, workflow_id)

    if waits:
        assert out["waits"] == [
            {"step": "post", "tool": "http.request", "fix": STEP_FIX.format(step="post")}
        ]
    else:
        assert out["status"] == "waiting_for_approval"


async def test_once_the_person_accepts_the_card_says_every_run_waits() -> None:
    box = Box()
    agent_id = _poster(box)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )

    asked = await _ask(box, workflow_id)
    out = await _ask(box, workflow_id, runs_wait_accepted=asked["accept_with"])

    assert out["status"] == "waiting_for_approval"
    [card] = _cards(box)
    assert (
        "Every run of this workflow will stop and wait for a person to approve: step post "
        '(http.request of agent "HN poster").'
    ) in card["description"]


async def test_accepting_changes_nothing_when_nothing_waits() -> None:
    box = Box()
    agent_id = _poster(box, approval_off=True, safe=True)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )

    out = await _ask(box, workflow_id, runs_wait_accepted=FAKE_FINGERPRINT)

    assert out["status"] == "waiting_for_approval"
    [card] = _cards(box)
    assert "Every run" not in card["description"]


async def test_an_agent_that_cannot_be_read_is_taken_to_wait() -> None:
    box = Box()
    parent = box.api.add_agent(
        "Coordinator",
        tools=[],
        child_agents=["agt_gone"],
        current_version=1,
        unpublished_changes=False,
    )
    workflow_id = _workflow(
        box, "trigger.watcher", _node("work", "agent.published", {"agent_id": parent})
    )

    out = await _ask(box, workflow_id)

    assert out["waits"] == [
        {
            "step": "work",
            "agent_id": "agt_gone",
            "fix": "the agent agt_gone could not be read, so it is taken to wait",
        }
    ]


async def test_every_step_that_calls_an_agent_is_reported() -> None:
    """The agent is read once, and each step calling it is still named, in the answer and on
    the card."""
    box = Box()
    agent_id = _poster(box)
    workflow_id = _workflow(
        box,
        "trigger.watcher",
        _node("first", "agent.published", {"agent_id": agent_id}),
        _node("second", "agent.published", {"agent_id": agent_id}),
    )

    out = await _ask(box, workflow_id)

    assert [w["step"] for w in out["waits"]] == ["first", "second"]
    assert box.api.operations().count("getAgent") == 1
    await _ask(box, workflow_id, runs_wait_accepted=out["accept_with"])
    [card] = _cards(box)
    assert 'step first (http.request of agent "HN poster"); step second' in card["description"]


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"tools": None}, "tools"),
        ({"tools": "http.request"}, "tools"),
        ({"tools": [{"schema_version": 1}]}, "tools"),
        ({"tools": ["http.request"]}, "tools"),
        ({"child_agents": None}, "child agents"),
        ({"child_agents": [{"id": "agt_x"}]}, "child agents"),
    ],
)
async def test_a_list_that_cannot_be_read_is_taken_to_wait(
    fields: dict[str, Any], said: str
) -> None:
    """Not read is not empty: an agent whose tools or child agents cannot be read may wait."""
    box = Box()
    agent_id = box.api.add_agent(
        "Odd", current_version=1, unpublished_changes=False, **{"tools": [], **fields}
    )
    workflow_id = _workflow(
        box, "trigger.schedule", _node("work", "agent.published", {"agent_id": agent_id})
    )

    out = await _ask(box, workflow_id)

    assert out["status"] == "runs_will_wait"
    assert out["waits"] == [
        {
            "step": "work",
            "agent_id": agent_id,
            "fix": f'the {said} of agent "Odd" could not be read, so whether it waits cannot be '
            "told; it is taken to wait",
        }
    ]


async def test_an_output_message_step_waits_whatever_its_tool_effect() -> None:
    box = Box()
    box.api.tool_effects["chat.post"] = "read"
    step = _node(
        "say", "output.message", {"tool": {"tool_id": "chat.post"}, "to": "x", "subject": "s"}
    )
    workflow_id = _workflow(box, "trigger.schedule", step)

    out = await _ask(box, workflow_id)

    [wait] = out["waits"]
    assert (wait["step"], wait["tool"]) == ("say", "chat.post")


async def test_both_settings_do_not_hide_a_tool_whose_effect_cannot_be_read() -> None:
    """M9 fails closed on a tool M05 cannot describe: every call waits whatever its settings."""
    box = Box()
    agent_id = box.api.add_agent(
        "Mystery",
        tools=[
            {
                "tool_id": "acme.thing",
                "schema_version": 1,
                "approval_off": True,
                "safe_after_untrusted": True,
            }
        ],
        current_version=1,
        unpublished_changes=False,
    )
    step = _node(
        "call",
        "tool.call",
        {"tool": {"tool_id": "acme.other"}, "approval_off": True, "safe_after_untrusted": True},
    )
    workflow_id = _workflow(
        box, "trigger.schedule", _node("do", "agent.published", {"agent_id": agent_id}), step
    )

    out = await _ask(box, workflow_id)

    assert [(w["step"], w["tool"]) for w in out["waits"]] == [
        ("do", "acme.thing"),
        ("call", "acme.other"),
    ]
    assert all(w["fix"].startswith("it could not be read whether") for w in out["waits"])


@pytest.mark.parametrize("accepted", [FAKE_FINGERPRINT, None])
async def test_acceptance_on_a_first_call_does_not_skip_the_question(accepted: str | None) -> None:
    """Only the accept_with of a runs_will_wait answer for this draft is acceptance."""
    box = Box()
    box.api.approve_at_creation = True
    agent_id = _poster(box)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )

    args = {} if accepted is None else {"runs_wait_accepted": accepted}
    out = await _ask(box, workflow_id, **args)

    assert out["status"] == "runs_will_wait"
    assert _cards(box) == []


async def test_a_true_is_not_acceptance() -> None:
    box = Box()
    agent_id = _poster(box)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )

    out = await box.run(
        "workflows.request_publish", workflow_id=workflow_id, runs_wait_accepted=True
    )

    assert out.error is not None and out.error.code == "tool.input_invalid"
    assert _cards(box) == []


async def test_a_draft_that_changed_since_the_answer_is_asked_about_again() -> None:
    box = Box()
    agent_id = _poster(box)
    workflow_id = _workflow(
        box, "trigger.watcher", _node("post", "agent.published", {"agent_id": agent_id})
    )
    asked = await _ask(box, workflow_id)
    box.api.bump_workflow(workflow_id)

    out = await _ask(box, workflow_id, runs_wait_accepted=asked["accept_with"])

    assert out["status"] == "runs_will_wait"
    assert out["accept_with"] != asked["accept_with"]
    assert _cards(box) == []


async def test_agents_in_a_cycle_report_each_step_whichever_is_read_first() -> None:
    """A uses B and B uses A, and A posts. A step on A, then a step on B: B's own walk reaches A,
    so the second step is reported too, not hidden by a result computed below A."""
    box = Box()
    a = _poster(box)
    b = box.api.add_agent(
        "Other", tools=[], child_agents=[a], current_version=1, unpublished_changes=False
    )
    box.api.agents[a]["child_agents"] = [b]
    workflow_id = _workflow(
        box,
        "trigger.watcher",
        _node("on_a", "agent.published", {"agent_id": a}),
        _node("on_b", "agent.published", {"agent_id": b}),
    )

    out = await _ask(box, workflow_id)

    assert [(w["step"], w.get("tool")) for w in out["waits"]] == [
        ("on_a", "http.request"),
        ("on_b", "http.request"),
    ]


@pytest.mark.parametrize(
    ("settings", "waits"),
    [
        ({}, True),
        ({"safe_after_untrusted": True}, True),
        ({"approval_off": True}, True),
        ({"approval_off": True, "safe_after_untrusted": True}, False),
    ],
)
async def test_a_webhook_step_waits_as_a_tool_call_step_does(
    settings: dict[str, Any], waits: bool
) -> None:
    """``output.webhook`` names no tool, so the platform's is read for it (oaf-api#17)."""
    box = Box()
    box.api.tool_effects["http.request"] = "write_act"
    step = _node("post", "output.webhook", {"connection_id": "conn_1", "path": "/hook", **settings})
    out = await _ask(box, _workflow(box, "trigger.watcher", step))
    if waits:
        assert out["waits"] == [
            {"step": "post", "tool": "http.request", "fix": STEP_FIX.format(step="post")}
        ]
    else:
        assert out["status"] == "waiting_for_approval"


def test_the_platforms_tool_of_a_step_is_the_kernels() -> None:
    assert {k: t.tool_id for k, t in FIXED_TOOLS.items()} == workflows._FIXED_TOOLS
