# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The assistant's platform tools (phase 3 Task 8a; M15 section 3 and rules 1, 4, 5, 7)."""

import ast
import io
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from oaf_kernel.contracts.m05_tools import ToolCall
from oaf_kernel.contracts.m09_orchestrator import LedgerDecision, ToolPin
from oaf_kernel.contracts.m15_assistant import (
    API_OPERATIONS,
    API_PACKAGE_TOOLS,
    API_TOOLS,
    ASSISTANT_ALLOWED_OPERATIONS,
    ASSISTANT_TOOLS,
    MEMORY_OPERATIONS,
    MODEL_OPERATIONS,
    MODEL_PACKAGE_TOOLS,
    MODEL_TOOLS,
    PHASE_4_TOOLS,
    SECTION_3_TOOLS,
)
from oaf_kernel.errors import ApiError
from oaf_kernel.packages import parse_manifest, safe_extract

from oaf_box.agent.errors import StaleFencing
from oaf_box.assistant_tools import agents
from oaf_box.assistant_tools._api import OPERATIONS, RECORD_STEP, STEPS, Answer, Ctx, Failure
from oaf_box.assistant_tools.executor import (
    ENTRY_POINTS,
    PACKAGE_NAME,
    UNTRUSTED_TOOLS,
    AssistantToolExecutor,
    CodeMismatch,
    _owns,
    assistant_pin,
    assistant_tool_runner,
    manifest_descriptors,
    verified_descriptors,
)
from oaf_box.builtin import build, entry
from oaf_box.library import BoxToolRunner
from oaf_box.library.ledger import Ledger
from oaf_box.library.prepare import TRUST_FILE
from tests.assistant_tools.fake import CONVERSATION_ID, RUN_TOKEN, FakeAssistantApi
from tests.builtin.conftest import fingerprint

SOURCE = Path(__file__).resolve().parents[2] / "src" / "oaf_box" / "assistant_tools"
IDENTITY = "sha256:" + "0" * 64


def _descriptors() -> tuple[Any, ...]:
    data = json.dumps(build.manifest(spec=build.ASSISTANT)).encode()
    return manifest_descriptors(data, IDENTITY)


#: Each tool's schema version in the manifest: a tool's descriptor change bumps it (released.json).
SCHEMA = {d.tool_id: d.schema_version for d in _descriptors()}


class Box:
    """One assistant run's box: the fake API, the executor and the events it reported."""

    def __init__(self, mode: str | None = "build_agent") -> None:
        self.api = FakeAssistantApi()
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.executor = AssistantToolExecutor(
            self.api.client(),
            conversation_id=CONVERSATION_ID,
            mode=mode,
            descriptors=_descriptors(),
            emit=lambda t, p: self.events.append((t, p)),
        )

    async def run(self, tool: str, **args: Any) -> Any:
        return await self.executor.execute(
            ToolCall(tool_id=tool, schema_version=SCHEMA.get(tool, 1), input=args)
        )

    def lines(self, kind: str = "completed") -> list[dict[str, Any]]:
        return [p for t, p in self.events if t == f"run.tool_call.{kind}"]


@pytest.fixture
def box() -> Box:
    return Box()


# ---------------------------------------------------------------- the package and the contract


def test_steps_are_the_kernels_tool_map() -> None:
    """Every tool and step wraps the one operation the kernel's ``ASSISTANT_TOOLS``,
    ``API_TOOLS`` or ``MODEL_TOOLS`` names, and the operations reachable are the run's allowed
    ones less the engine's memory operations, plus the web API operations
    (OpenAgenticFramework#598) and the model list's (OpenAgenticFramework#653). The kernel
    declares both before it lists them, so the box ships them first; once the kernel joins the
    sets, the unions below change nothing."""
    assert STEPS == {**ASSISTANT_TOOLS, **API_TOOLS, **MODEL_TOOLS}
    assert (
        set(OPERATIONS)
        == (ASSISTANT_ALLOWED_OPERATIONS | API_OPERATIONS | MODEL_OPERATIONS) - MEMORY_OPERATIONS
    )
    assert set(STEPS.values()) == set(OPERATIONS)


def test_the_manifest_offers_section_3_tools_but_never_the_record() -> None:
    """Section 3's phase 3 and phase 4 tool names, exactly; the record is never offered."""
    parsed = parse_manifest(json.dumps(build.manifest(spec=build.ASSISTANT)).encode())
    names = {t.name for t in parsed.tools}
    assert parsed.name == PACKAGE_NAME
    assert (
        names
        == set(ENTRY_POINTS)
        == (SECTION_3_TOOLS | PHASE_4_TOOLS | API_PACKAGE_TOOLS | MODEL_PACKAGE_TOOLS)
        - {RECORD_STEP}
    )
    assert names == set(build.ASSISTANT.entry_points)
    assert {t.name for t in parsed.tools if t.effect == "read"} == {
        "agents.list",
        "agents.get",
        "tools.find",
        "tools.describe",
        "apis.describe",
        "connections.list",
        "runs.get",
        "runs.events",
        "workflows.get",
        "workflows.check_expression",
        "node_kinds.list",
        "recipes.find",
        "providers.list_models",
    }


def test_package_modules_use_the_standard_library_only() -> None:
    for module in build.ASSISTANT.modules:
        tree = ast.parse((SOURCE / f"{module}.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [(node.module or "").split(".")[0]]
            else:
                continue
            assert all(n in sys.stdlib_module_names for n in names), (module, names)


def test_entry_points_name_the_functions_the_executor_runs() -> None:
    for name, target in build.ASSISTANT.entry_points.items():
        module, _, function = target.partition(":")
        assert ENTRY_POINTS[name].__module__ == f"oaf_box.assistant_tools.{module}"
        assert ENTRY_POINTS[name].__name__ == function


def test_the_wheel_carries_the_modules_byte_for_byte() -> None:
    name, blob = build.wheel("0.1.0", build.ASSISTANT)
    assert name == "oaf_assistant-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(io.BytesIO(blob)) as wheel:
        for module in build.ASSISTANT.modules:
            packed = wheel.read(f"oaf_assistant/{module}.py")
            assert packed == (SOURCE / f"{module}.py").read_bytes()
        assert "executor.py" not in " ".join(wheel.namelist())


def test_signed_mount_verifies_and_a_tampered_one_does_not(tmp_path: Path) -> None:
    root = Ed25519PrivateKey.generate()
    identity, mount = build.write_mount(tmp_path / "a", root, spec=build.ASSISTANT)
    trust = build.platform_trust(fingerprint(root))
    assert build.verify_mount(mount, trust, spec=build.ASSISTANT) == identity
    found = verified_descriptors(mount, trust)
    assert {d.tool_id for d in found} == set(ENTRY_POINTS)
    assert {d.identity_digest for d in found} == {identity}
    assert next(mount.glob("*.sig")).name.startswith("oaf-assistant-")
    other = build.platform_trust(fingerprint(Ed25519PrivateKey.generate()))
    with pytest.raises(ApiError):
        verified_descriptors(mount, other)
    # The manifest changed after signing (a tool's schema loosened): refused.
    tree = safe_extract(mount / "package.oafx", tmp_path / "tree")
    manifest = json.loads((tree / "oaf-extension.json").read_text())
    manifest["tools"][0]["input_schema"] = {"type": "object"}
    (tree / "oaf-extension.json").write_text(json.dumps(manifest))
    build.pack(tree, mount / "package.oafx")
    with pytest.raises(ApiError):
        verified_descriptors(mount, trust)


def test_executor_offers_only_assistant_package_descriptors(box: Box) -> None:
    with pytest.raises(ValueError):
        manifest_descriptors(json.dumps(build.manifest()).encode(), IDENTITY)
    assert {d.tool_id for d in box.executor.descriptors} == set(ENTRY_POINTS)


# ---------------------------------------------------------------- one call per log line


async def _each_tool(box: Box) -> dict[str, dict[str, Any]]:
    agent = box.api.add_agent(tested=True)
    return {
        "agents.list": {},
        "agents.get": {"agent_id": agent},
        "agents.create": {"name": "Mail helper"},
        "agents.update_draft": {"agent_id": agent, "changes": {"prompt": "Be brief."}},
        "agents.add_tool": {"agent_id": agent, "tool_id": "gmail.search"},
        "agents.remove_tool": {"agent_id": agent, "tool_id": "gmail.search"},
        "agents.lock": {"agent_id": agent, "action": "renew"},
        "tools.find": {"q": "mail"},
        "tools.describe": {"tool_id": "gmail.search", "schema_version": 1},
        "connections.list": {"kinds": True},
        "connections.request_setup": {"connection_kind": "gmail"},
        "agents.request_test_run": {"agent_id": agent, "input": {"text": "hi"}},
        "agents.request_publish": {"agent_id": agent},
        "runs.get": {"run_id": "run_1"},
        "runs.events": {"run_id": "run_1"},
        "onboarding.ask": {"goals": "triage mail"},
        "onboarding.save_profile": {"skipped": True},
    }


async def test_each_tool_makes_exactly_one_public_call(box: Box) -> None:
    """Every log-pane line maps to one API call: per tool, the ``run.tool_call.completed`` lines
    equal the recorded HTTP calls, excluding ``record_change``, one for one and in order, each
    line named for the step whose operation was called."""
    calls = await _each_tool(box)
    # phase 4's: test_workflow_tools; the model list's (in section 3 once listed): test_model_tools
    assert set(calls) == SECTION_3_TOOLS - {RECORD_STEP} - MODEL_PACKAGE_TOOLS
    for tool, args in calls.items():
        before_events, before_calls = len(box.lines()), len(box.api.requests)
        result = await box.run(tool, **args)
        assert result.error is None, (tool, result.error)
        lines = box.lines()[before_events:]
        made = [r.operation for r in box.api.requests[before_calls:]]
        shown = [op for op in made if op != "recordAssistantChange"]
        assert len(lines) == len(shown), tool
        assert [STEPS[line["tool_id"]] for line in lines] == shown, tool
        assert all(_owns(tool, line["tool_id"]) for line in lines)
        if tool in ("agents.update_draft", "agents.add_tool", "agents.remove_tool"):
            assert shown == ["getAgent", "updateAgentDraft"], tool
        elif tool == "agents.request_test_run":
            assert shown == ["getAgent", "createPendingAction"], tool
        elif tool == "agents.request_publish":
            # The draft's latest test run is read before the card (OpenAgenticFramework#750).
            assert shown == ["getAgent", "listRuns", "createPendingAction"], tool
        elif tool == "tools.find":
            # The tool search and, in the same tool call, the API catalogue (#598 rule 1).
            assert shown == ["listTools", "listApiCatalogue"], tool
        elif tool == "runs.get":
            # An ended run is read for its failed tool calls in the same tool call.
            assert shown == ["getRun", "listRunEvents"], tool
        else:
            assert len(shown) == 1, tool
    assert len(box.lines("started")) == len(box.lines())


async def test_a_tool_reaches_only_its_own_steps() -> None:
    assert _owns("agents.request_publish", "agents.request_publish.confirmed")
    assert _owns("agents.update_draft", "agents.get")
    assert _owns("agents.update_draft", RECORD_STEP)
    assert not _owns("agents.update_draft", "agents.request_publish.confirmed")
    assert not _owns("runs.get", "agents.get")
    assert not _owns("tools.find", RECORD_STEP)
    assert not _owns("agents.get", "agents.get_anything")
    box = Box()

    async def sneaky(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
        await ctx.call("agents.request_publish.confirmed", path={"agent_id": "agt_1"})
        return {}

    real = ENTRY_POINTS["runs.events"]
    ENTRY_POINTS["runs.events"] = sneaky
    try:
        result = await box.run("runs.events", run_id="run_1")
    finally:
        ENTRY_POINTS["runs.events"] = real
    assert result.error is not None and result.error.code == "platform.internal"
    assert box.api.requests == []


# ---------------------------------------------------------------- changes and their records


async def test_changing_tools_record_change_after_success_only(box: Box) -> None:
    agent = box.api.add_agent(prompt="old")
    ok = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "new"})
    assert ok.error is None and ok.output["change"]["recorded"] is True
    forward, record = box.api.requests[-2], box.api.requests[-1]
    assert (forward.operation, record.operation) == ("updateAgentDraft", "recordAssistantChange")
    assert record.body == {
        "request_id": box.api.changes[0]["request_id"],
        "operation_id": "updateAgentDraft",
        "target_kind": "agent",
        "target_id": agent,
        "revision_after": 2,
    }
    assert "reversing_call" not in record.body  # R19: the box never supplies a reversal

    created = await box.run("agents.create", name="New one")
    assert created.error is None and box.api.operations()[-2:] == [
        "createAgent",
        "recordAssistantChange",
    ]
    assert box.api.requests[-1].body["operation_id"] == "createAgent"

    # A refused write records nothing.
    count = len(box.api.changes)
    box.api.fail_next("updateAgentDraft", "agent.locked")
    refused = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "x"})
    assert refused.error is not None and refused.error.code == "agent.locked"
    assert len(box.api.changes) == count and box.api.operations()[-1] == "updateAgentDraft"

    # A change that changes nothing writes nothing and records nothing.
    same = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "new"})
    assert same.error is None and same.output["changed"] is False
    assert box.api.operations()[-1] == "getAgent" and len(box.api.changes) == count

    # Reads, locks and requests never record.
    for tool, args in (
        ("agents.get", {"agent_id": agent}),
        ("agents.lock", {"agent_id": agent, "action": "acquire"}),
        ("agents.request_publish", {"agent_id": agent}),
    ):
        await box.run(tool, **args)
    assert len(box.api.changes) == count


async def test_a_failed_record_never_fails_the_change(box: Box) -> None:
    agent = box.api.add_agent()
    box.api.fail_next("recordAssistantChange", "assistant.change_not_recorded")
    result = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "p"})
    assert result.error is None and result.output["changed"] is True
    assert result.output["change"] == {
        "status": "not_recorded",
        "recorded": False,
        "code": "assistant.change_not_recorded",
    }


async def test_a_write_that_loses_the_race_refuses_rather_than_recomputing(box: Box) -> None:
    """A draft that moved is a conflict, not a second attempt at a different change.

    This replaces `test_a_write_that_loses_the_race_rereads_and_retries_once`. The retry re-read the
    draft, called `body_for` again and wrote the **new** body at the new revision. `body_for` is a
    diff against the draft it is given, so after anything moved the second write is not the change
    the first one was -- and where the call waits for a person, as an assistant's write calls do,
    that applies a change nobody was shown.

    The operation list is asserted, not only the error: a single `getAgent` and a single
    `updateAgentDraft`. An assertion on the error code alone would pass against a retry that failed
    twice, which is what the test this replaces did.

    **What it proves, exactly:** no second read and no second write. A round pointed out that it
    does *not* prove "nothing was recomputed" -- an implementation could call `body_for` again
    in-process and still show these two operations. Proving that needs a counter on `body_for`,
    which this harness does not reach, so the claim is narrowed to what the operations show rather
    than asserted beyond them. The HTTP retry this change removes cannot pass: it would show a
    second `updateAgentDraft`, or succeed.
    """
    agent = box.api.add_agent()
    box.api.fail_next("updateAgentDraft", "agent.stale_draft")
    lost = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "p"})
    assert lost.error is not None and lost.error.code == "agent.stale_draft"
    assert "propose the change against what it says now" in (lost.error.message or "")
    assert box.api.operations() == ["getAgent", "updateAgentDraft"]

    # And the ordinary path is untouched: one read, one write, one recorded change.
    box.api.requests.clear()
    ok = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "q"})
    assert ok.error is None
    assert box.api.operations() == ["getAgent", "updateAgentDraft", "recordAssistantChange"]


async def test_every_change_starts_from_the_current_draft(box: Box) -> None:
    """A person's hand edit since the last turn is read first and written over nothing (rule 4)."""
    agent = box.api.add_agent(
        tools=[
            {
                "tool_id": "rss.read",
                "schema_version": 1,
                "approval_off": True,
                "safe_after_untrusted": False,
            }
        ]
    )
    box.api.bump(agent, prompt="hand edit")
    result = await box.run("agents.add_tool", agent_id=agent, tool_id="gmail.send")
    assert result.error is None
    patch = next(r for r in box.api.requests if r.operation == "updateAgentDraft")
    assert patch.headers["if-match"] == "2"
    assert patch.body == {
        "tools": [
            {
                "tool_id": "rss.read",
                "schema_version": 1,
                "approval_off": True,
                "safe_after_untrusted": False,
            },
            {"tool_id": "gmail.send"},
        ]
    }
    assert box.api.agents[agent]["prompt"] == "hand edit"


@pytest.mark.parametrize(
    "changes",
    [
        {"approval_off": True},
        {"safe_after_untrusted": True},
        {"tools": [{"tool_id": "gmail.send", "approval_off": True}]},
        {"prompt": "fine", "tools": []},
        {},
    ],
)
async def test_update_draft_refuses_anything_but_draft_fields(
    box: Box, changes: dict[str, Any]
) -> None:
    """Tool and approval settings are never the assistant's to set: refused before any call."""
    agent = box.api.add_agent()
    result = await box.run("agents.update_draft", agent_id=agent, changes=changes)
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert box.api.requests == []


@pytest.mark.parametrize("changes", [{"approval_off": True}, {"tools": []}, {}])
async def test_update_draft_refuses_them_in_the_module_too(changes: dict[str, Any]) -> None:
    """The module's own check, without the manifest schema in front of it."""
    sent: list[str] = []

    async def send(step: str, *args: Any) -> Answer:
        sent.append(step)
        return Answer({"id": "agt_1", "revision": 1})

    ctx = Ctx(send=send, run_id="run_1", conversation_id=CONVERSATION_ID, mode="build_agent")
    with pytest.raises(Failure) as refused:
        await agents.update_draft(ctx, {"agent_id": "agt_1", "changes": changes})
    assert refused.value.code == "tool.input_invalid" and sent == []


async def test_add_tool_cannot_turn_approval_off(box: Box) -> None:
    agent = box.api.add_agent()
    result = await box.run(
        "agents.add_tool", agent_id=agent, tool_id="gmail.send", approval_off=True
    )
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert box.api.requests == []


# ---------------------------------------------------------------- requests for a person


async def test_publish_tool_never_calls_publish_without_approved_action(box: Box) -> None:
    agent = box.api.add_agent(tested=True)
    other = box.api.add_agent("Other")

    asked = await box.run("agents.request_publish", agent_id=agent)
    assert asked.output["status"] == "waiting_for_approval"
    action_id = asked.output["action_id"]
    created = box.api.actions[action_id]
    assert created["kind"] == "assistant_change" and created["created_by_run"]
    assert created["confirms"] == {
        "operation_id": "publishAgent",
        "target_kind": "agent",
        "target_id": agent,
        "revision": 1,
    }

    # Still open: no publish.
    open_ = await box.run("agents.request_publish", agent_id=agent, action_id=action_id)
    assert open_.output["status"] == "waiting_for_approval"
    # An action for another agent, or for another operation, is never used.
    wrong = await box.run("agents.request_publish", agent_id=other, action_id=action_id)
    assert wrong.error is not None and wrong.error.code == "tool.input_invalid"
    tested = await box.run("agents.request_test_run", agent_id=agent, input={})
    box.api.answer(tested.output["action_id"], "approve")
    swapped = await box.run(
        "agents.request_publish", agent_id=agent, action_id=tested.output["action_id"]
    )
    assert swapped.error is not None and swapped.error.code == "tool.input_invalid"
    # Rejected: no publish.
    rejected = await box.run("agents.request_publish", agent_id=agent)
    box.api.answer(rejected.output["action_id"], "reject")
    no = await box.run(
        "agents.request_publish", agent_id=agent, action_id=rejected.output["action_id"]
    )
    assert no.output["status"] == "rejected"
    assert "publishAgent" not in box.api.operations() and box.api.published == []

    # Approved: exactly one publish, with the action's id, at the approved revision.
    box.api.answer(action_id, "approve")
    done = await box.run("agents.request_publish", agent_id=agent, action_id=action_id)
    assert done.error is None and done.output["status"] == "done"
    publish = [r for r in box.api.requests if r.operation == "publishAgent"]
    assert len(publish) == 1
    assert publish[0].body == {"approved_action_id": action_id}
    assert publish[0].headers["if-match"] == "1"
    assert box.api.published == [(agent, 1)]
    # Used once: asking again with it calls nothing.
    again = await box.run("agents.request_publish", agent_id=agent, action_id=action_id)
    assert again.output["status"] == "already_used" and len(box.api.published) == 1


async def test_publish_after_the_draft_moved_is_refused_and_never_retried(box: Box) -> None:
    agent = box.api.add_agent(tested=True)
    asked = await box.run("agents.request_publish", agent_id=agent)
    box.api.answer(asked.output["action_id"], "approve")
    box.api.bump(agent, prompt="edited after approval")
    result = await box.run(
        "agents.request_publish", agent_id=agent, action_id=asked.output["action_id"]
    )
    assert result.error is not None
    assert result.error.code == "pending_action.changed_since_approval"
    assert box.api.operations().count("publishAgent") == 1 and box.api.published == []


async def test_test_run_goes_through_an_approval(box: Box) -> None:
    agent = box.api.add_agent()
    asked = await box.run("agents.request_test_run", agent_id=agent, input={"q": 1})
    assert "startAgentTestRun" not in box.api.operations()
    box.api.answer(asked.output["action_id"], "approve")
    done = await box.run(
        "agents.request_test_run",
        agent_id=agent,
        input={"q": 1},
        action_id=asked.output["action_id"],
    )
    assert done.output["status"] == "done" and len(box.api.test_runs) == 1
    start = next(r for r in box.api.requests if r.operation == "startAgentTestRun")
    assert start.body == {"input": {"q": 1}, "approved_action_id": asked.output["action_id"]}


async def test_connection_setup_is_a_form_and_never_connects(box: Box) -> None:
    asked = await box.run("connections.request_setup", connection_kind="gmail")
    action = box.api.actions[asked.output["action_id"]]
    assert action["kind"] == "form"
    assert action["form_schema"]["x-oaf-connection-kind"] == "gmail"
    box.api.answer(asked.output["action_id"], "approve")
    read = await box.run(
        "connections.request_setup", connection_kind="gmail", action_id=asked.output["action_id"]
    )
    assert read.output["status"] == "connected"
    wrong = await box.run(
        "connections.request_setup",
        connection_kind="github_token",
        action_id=asked.output["action_id"],
    )
    assert wrong.error is not None and wrong.error.code == "tool.input_invalid"
    assert set(box.api.operations()) == {"createPendingAction", "getPendingAction"}


async def test_the_sixth_onboarding_question_is_refused_as_a_result(box: Box) -> None:
    for _ in range(5):
        assert (await box.run("onboarding.ask")).error is None
    sixth = await box.run("onboarding.ask")
    assert sixth.error is not None and sixth.error.code == "assistant.onboarding_question_limit"
    assert box.api.requests[-1].body == {"question_asked": True}


# ---------------------------------------------------------------- untrusted output, secrets, stops


#: Written out here, not read from the executor: the tools whose results carry outside text.
OUTSIDE_TEXT = {"tools.find", "tools.describe", "runs.get", "runs.events", "connections.list"}
#: Phase 4: a previewed item is a run's or a sample's data (``test_workflow_tools``).
WORKFLOW_OUTSIDE_TEXT = {"workflows.check_expression"}
#: OpenAgenticFramework#598: an entry's operation summaries come from the API's description
#: (``test_api_tools``).
API_OUTSIDE_TEXT = {"apis.describe"}
#: OpenAgenticFramework#653: model names come from the provider's listing (``test_model_tools``).
MODEL_OUTSIDE_TEXT = {"providers.list_models"}


async def test_outside_text_is_marked_untrusted(box: Box) -> None:
    assert UNTRUSTED_TOOLS == (
        OUTSIDE_TEXT | WORKFLOW_OUTSIDE_TEXT | API_OUTSIDE_TEXT | MODEL_OUTSIDE_TEXT
    )
    agent = box.api.add_agent()
    for tool, args in (await _each_tool(box)).items():
        box.events.clear()
        if "agent_id" in args:
            args = {**args, "agent_id": agent}
        result = await box.run(tool, **args)
        marked = [p for t, p in box.events if t == "run.input.marked_untrusted"]
        if tool in OUTSIDE_TEXT:
            assert result.untrusted and len(marked) == 1, tool
            assert marked[0]["source"] == "tool_result"
            assert all(line["untrusted"] for line in box.lines())
        else:
            assert not result.untrusted and marked == [], tool
            assert not any(line["untrusted"] for line in box.lines())


async def test_no_token_reaches_a_result_or_an_event(box: Box) -> None:
    for tool, args in (await _each_tool(box)).items():
        result = await box.run(tool, **args)
        assert RUN_TOKEN not in result.model_dump_json()
    assert RUN_TOKEN not in json.dumps(box.events)
    assert all("authorization" not in json.dumps(p).lower() for _, p in box.events)


async def test_a_stop_answer_is_raised_not_returned(box: Box) -> None:
    box.api.fail_next("listAgents", "run_operation.stale_fencing")
    with pytest.raises(StaleFencing):
        await box.run("agents.list")
    assert box.api.operations() == ["listAgents"]
    with pytest.raises(StaleFencing):
        await box.run("agents.list")
    assert box.api.operations() == ["listAgents"]  # nothing more is sent


async def test_unknown_tools_and_bad_input_call_nothing(box: Box) -> None:
    record = await box.run(
        RECORD_STEP,
        request_id="r",
        operation_id="createAgent",
        target_kind="agent",
        target_id="agt_1",
        revision_after=1,
    )
    assert record.error is not None and record.error.code == "tool.not_found"
    bad = await box.run("agents.get", agent_id="../../v1/admin")
    assert bad.error is not None and bad.error.code == "tool.input_invalid"
    assert box.api.requests == []


async def test_the_library_runs_the_assistants_tools_through_the_executor(box: Box) -> None:
    runner = BoxToolRunner(assistant=box.executor)
    assert {d.tool_id for d in runner.descriptors} >= set(ENTRY_POINTS)
    result = await runner.execute(ToolCall(tool_id="agents.list", schema_version=1, input={}))
    assert result.error is None and box.api.operations() == ["listAgents"]


# ---------------------------------------------------------------- round 1


async def test_a_record_that_times_out_leaves_the_change_done_and_its_record_unknown(
    box: Box,
) -> None:
    """The draft write succeeded; a record call with no answer is ``unknown``, never a failure
    that would invite the model to make the change again."""
    agent = box.api.add_agent()
    box.api.drops.append("recordAssistantChange")
    result = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "p"})
    assert result.error is None and result.output["changed"] is True
    assert result.output["change"] == {"status": "unknown", "recorded": False}
    assert box.api.operations() == ["getAgent", "updateAgentDraft", "recordAssistantChange"]
    assert box.api.agents[agent]["prompt"] == "p"


async def test_a_test_run_approval_binds_its_input(box: Box) -> None:
    agent = box.api.add_agent()
    asked = await box.run("agents.request_test_run", agent_id=agent, input={"q": 1})
    action_id = asked.output["action_id"]
    description = box.api.actions[action_id]["description"]
    digest = agents.request_digest({"input": {"q": 1}})
    assert description.endswith(f"{agents.BINDING_PREFIX}{digest}")
    assert '"q": 1' in description  # the person sees the input they approve
    box.api.answer(action_id, "approve")
    for other in ({"input": {"q": 2}}, {"input": {}}):
        changed = await box.run(
            "agents.request_test_run", agent_id=agent, action_id=action_id, **other
        )
        assert changed.error is not None and changed.error.code == "tool.input_invalid"
    assert "startAgentTestRun" not in box.api.operations()
    done = await box.run(
        "agents.request_test_run", agent_id=agent, action_id=action_id, input={"q": 1}
    )
    assert done.output["status"] == "done" and len(box.api.test_runs) == 1


async def test_a_test_run_action_without_its_binding_is_never_used(box: Box) -> None:
    agent = box.api.add_agent()
    asked = await box.run("agents.request_test_run", agent_id=agent, input={})
    action_id = asked.output["action_id"]
    box.api.actions[action_id]["description"] = "Run a test."  # no digest line
    box.api.answer(action_id, "approve")
    result = await box.run("agents.request_test_run", agent_id=agent, action_id=action_id, input={})
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert "startAgentTestRun" not in box.api.operations()


def _signed(tmp_path: Path) -> tuple[Ed25519PrivateKey, Path]:
    root = Ed25519PrivateKey.generate()
    _, mount = build.write_mount(tmp_path / "assistant", root, spec=build.ASSISTANT)
    return root, mount


def test_the_installed_code_must_be_the_signed_code(tmp_path: Path) -> None:
    root, mount = _signed(tmp_path)
    trust = build.platform_trust(fingerprint(root))
    copy = tmp_path / "installed"
    copy.mkdir()
    for module in build.ASSISTANT.modules:
        (copy / f"{module}.py").write_bytes((SOURCE / f"{module}.py").read_bytes())
    assert {d.tool_id for d in verified_descriptors(mount, trust, installed=copy)} == set(
        ENTRY_POINTS
    )
    agents_py = copy / "agents.py"
    # **Appended, not a literal swap.** This used to mutate by replacing `"attempt == 1"` -- a
    # string in `agents.py`. When that line was removed, the `replace` matched nothing, the file was
    # left byte-identical, and the mutation became a no-op. It happened to fail loudly here because
    # the next line is `pytest.raises`, so the absence showed up as DID NOT RAISE rather than as a
    # silent pass -- but a mutation anchored on a literal in another module stops mutating the day
    # that literal moves, and nothing says so. Appending cannot miss.
    agents_py.write_bytes(agents_py.read_bytes() + b"\n# not the signed bytes\n")
    with pytest.raises(CodeMismatch):
        verified_descriptors(mount, trust, installed=copy)
    agents_py.unlink()
    with pytest.raises(CodeMismatch):
        verified_descriptors(mount, trust, installed=copy)


class Layout:
    """A box as the runner lays it out for an assistant run: the pinned copy's mount under the
    packages directory and the installation's trust root under the trust directory."""

    def __init__(self, tmp_path: Path, root: Ed25519PrivateKey | None = None) -> None:
        self.root = root or Ed25519PrivateKey.generate()
        self.packages = tmp_path / "packages"
        self.identity, self.mount = build.write_mount(
            self.packages, self.root, spec=build.ASSISTANT
        )
        self.version = json.loads((SOURCE / "oaf-extension.json").read_text(encoding="utf-8"))[
            "version"
        ]
        self.trust = tmp_path / "trust"
        self.trust.mkdir()
        trust = build.platform_trust(fingerprint(self.root))
        (self.trust / TRUST_FILE).write_text(trust.model_dump_json(), encoding="utf-8")

    def pins(self, **update: Any) -> list[ToolPin]:
        fields: dict[str, Any] = {
            "package": "oaf/assistant",
            "package_version": self.version,
            "identity_digest": self.identity,
        }
        fields.update(update)
        return [
            ToolPin(tool_id=tool, schema_version=SCHEMA[tool], **fields)
            for tool in ("agents.get", "agents.update_draft")
        ]

    def runner(self, client: Any, *, pins: list[ToolPin] | None = None, **kw: Any) -> Any:
        kw.setdefault("env", {})
        kw.setdefault("mode", "build_agent")
        return assistant_tool_runner(
            client,
            conversation_id=CONVERSATION_ID,
            pins=self.pins() if pins is None else pins,
            packages_dir=self.packages,
            trust_dir=self.trust,
            **kw,
        )


async def test_a_production_built_runner_calls_an_assistant_tool(tmp_path: Path) -> None:
    box = Layout(tmp_path)
    api = FakeAssistantApi()
    client = api.client()
    runner = box.runner(client)
    agent = api.add_agent()
    result = await runner.execute(
        ToolCall(
            tool_id="agents.update_draft",
            schema_version=SCHEMA["agents.update_draft"],
            input={"agent_id": agent, "changes": {"prompt": "built"}},
        )
    )
    assert result.error is None and result.output["change"]["status"] == "recorded"
    await client.events.flush(5)
    lines = [
        e["payload"]["tool_id"] for e in api.run_events if e["type"] == "run.tool_call.completed"
    ]
    assert lines == ["agents.get", "agents.update_draft"]
    await client.events.aclose()


async def test_a_production_runner_reports_through_the_callers_emit(tmp_path: Path) -> None:
    """An engine that sends the run's events through its own sink passes ``emit``: every line goes
    there and none through the client's own event sender."""
    box = Layout(tmp_path)
    api = FakeAssistantApi()
    client = api.client()
    seen: list[tuple[str, dict[str, Any]]] = []
    runner = box.runner(client, emit=lambda t, p: seen.append((t, p)))
    agent = api.add_agent()
    result = await runner.execute(
        ToolCall(tool_id="agents.get", schema_version=1, input={"agent_id": agent})
    )
    assert result.error is None
    assert [p["tool_id"] for t, p in seen if t == "run.tool_call.completed"] == ["agents.get"]
    await client.events.flush(5)
    assert api.run_events == []
    await client.events.aclose()


async def test_a_production_runner_refuses_to_start_on_anything_unverified(
    tmp_path: Path,
) -> None:
    box = Layout(tmp_path)
    client = FakeAssistantApi().client()
    assert box.runner(client) is not None
    # No trust root mounted, or one that pins another root.
    (box.trust / TRUST_FILE).unlink()
    with pytest.raises(ApiError):
        box.runner(client)
    other = build.platform_trust(fingerprint(Ed25519PrivateKey.generate()))
    (box.trust / TRUST_FILE).write_text(other.model_dump_json(), encoding="utf-8")
    with pytest.raises(ApiError):
        box.runner(client)
    box = Layout(tmp_path / "again")
    changed = tmp_path / "changed"
    changed.mkdir()
    for module in build.ASSISTANT.modules:
        (changed / f"{module}.py").write_bytes((SOURCE / f"{module}.py").read_bytes())
    (changed / "record.py").write_text("# not the signed code\n")
    with pytest.raises(CodeMismatch):
        box.runner(client, installed=changed)


async def test_an_assistant_spec_with_no_pin_gets_no_tools_from_anywhere(tmp_path: Path) -> None:
    """No pin, no tools: not from the packages directory, and not from ``OAF_ASSISTANT_DIR``
    either, even when it holds a valid signed copy (M15 section 3, ruling 4 of glue#395)."""
    box = Layout(tmp_path)
    client = FakeAssistantApi().client()
    for env in ({}, {"OAF_ASSISTANT_DIR": str(box.packages)}):
        with pytest.raises(ValueError, match="pins no oaf/assistant"):
            box.runner(client, pins=[], env=env)


async def test_the_runner_reads_only_the_pinned_copy(tmp_path: Path) -> None:
    box = Layout(tmp_path)
    client = FakeAssistantApi().client()
    # Another identity: nothing is mounted under it, so nothing is read.
    with pytest.raises(ValueError, match="not mounted"):
        box.runner(client, pins=box.pins(identity_digest="sha256:" + "0" * 64))
    # The right mount under a pin naming another version: refused after it verifies.
    with pytest.raises(ValueError, match="not the pinned copy"):
        box.runner(client, pins=box.pins(package_version="9.9.9"))
    # A pin of another package, a pin with no identity, and pins of two copies.
    with pytest.raises(ValueError):
        box.runner(client, pins=box.pins(package="acme/echo"))
    with pytest.raises(ValueError):
        box.runner(client, pins=box.pins(package=None, package_version=None, identity_digest=None))
    two = [*box.pins(), *box.pins(identity_digest="sha256:" + "0" * 64)]
    with pytest.raises(ValueError, match="one copy"):
        assistant_pin(two)
    # A mount whose directory is named for the pin but holds another copy fails to verify as it.
    stranger = Layout(tmp_path / "stranger", box.root)
    stand_in = box.packages / ("0" * 64)
    stand_in.mkdir()
    for entry_ in stranger.mount.iterdir():
        (stand_in / entry_.name).write_bytes(entry_.read_bytes())
    with pytest.raises(ValueError):
        box.runner(client, pins=box.pins(identity_digest="sha256:" + "0" * 64))
    # A symlink at the pinned copy's path is not a mount, even when it points at the real one.
    real = box.mount.rename(tmp_path / "elsewhere")
    box.mount.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="not mounted"):
        box.runner(client)


async def test_the_development_directory_only_moves_where_the_pinned_copy_is_found(
    tmp_path: Path,
) -> None:
    box = Layout(tmp_path)
    client = FakeAssistantApi().client()
    moved = tmp_path / "dev"
    box.packages.rename(moved)
    with pytest.raises(ValueError, match="not mounted"):
        box.runner(client)
    # Set explicitly: the same pinned copy is found there and verifies as it does when mounted.
    assert box.runner(client, env={"OAF_ASSISTANT_DIR": str(moved)}) is not None
    # It cannot supply a copy the run did not pin.
    with pytest.raises(ValueError, match="not mounted"):
        box.runner(
            client,
            pins=box.pins(identity_digest="sha256:" + "1" * 64),
            env={"OAF_ASSISTANT_DIR": str(moved)},
        )
    # An unset or empty variable is the runner's directory, never a default of its own.
    with pytest.raises(ValueError, match="not mounted"):
        box.runner(client, env={"OAF_ASSISTANT_DIR": ""})


def test_the_builtin_path_accepts_only_the_builtin_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, mount = _signed(tmp_path)
    trust = build.platform_trust(fingerprint(root))
    with pytest.raises(ValueError):
        build.verify_mount(mount, trust)  # the built-in path's default
    monkeypatch.setenv(entry.ROOT_FINGERPRINT_ENV, fingerprint(root))
    monkeypatch.setenv(entry.BUILTIN_DIR_ENV, str(mount.parent))
    assert entry.main(["true"]) == entry.EXIT_REFUSED
    builtin_identity, builtin_mount = build.write_mount(tmp_path / "builtin", root)
    with pytest.raises(ValueError):
        build.verify_mount(builtin_mount, trust, spec=build.ASSISTANT)
    with pytest.raises(ValueError):
        verified_descriptors(builtin_mount, trust)


@pytest.mark.parametrize("creator", [None, "missing", "run_someone_else"])
@pytest.mark.parametrize("tool", ["agents.request_publish", "agents.request_test_run"])
async def test_an_agent_approval_not_made_by_this_run_is_never_used(
    box: Box, tool: str, creator: str | None
) -> None:
    """Fail closed: the action must name this run as its creator, exactly; a missing or null
    ``created_by_run`` is refused like another run's."""
    agent = box.api.add_agent(tested=True)
    args: dict[str, Any] = {"input": {}} if tool.endswith("test_run") else {}
    asked = await box.run(tool, agent_id=agent, **args)
    action_id = asked.output["action_id"]
    action = box.api.actions[action_id]
    if creator == "missing":
        del action["created_by_run"]
    else:
        action["created_by_run"] = creator
    box.api.answer(action_id, "approve")
    result = await box.run(tool, agent_id=agent, action_id=action_id, **args)
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert box.api.published == [] and box.api.test_runs == []


async def test_a_person_editing_the_draft_is_a_plain_refusal_and_writes_nothing(box: Box) -> None:
    """oaf-api#602: the assistant's write takes the edit lock itself, so ``agent.locked`` means a
    person pressed Edit and is still editing. The assistant is told so in words it can repeat, and
    nothing is written or recorded."""
    agent = box.api.add_agent()
    box.api.fail_next("updateAgentDraft", "agent.locked")
    refused = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "p"})
    assert refused.error is not None and refused.error.code == "agent.locked"
    assert "editor is done" in (refused.error.message or "")
    assert box.api.operations() == ["getAgent", "updateAgentDraft"]


async def test_an_approved_publish_refused_by_a_person_editing_says_so(box: Box) -> None:
    agent = box.api.add_agent(tested=True)
    asked = await box.run("agents.request_publish", agent_id=agent)
    box.api.answer(asked.output["action_id"], "approve")
    box.api.fail_next("publishAgent", "agent.locked")
    refused = await box.run(
        "agents.request_publish", agent_id=agent, action_id=asked.output["action_id"]
    )
    assert refused.error is not None and refused.error.code == "agent.locked"
    assert "editor is done" in (refused.error.message or "")
    assert box.api.published == []


class _AnsweringLedger:
    """M9's ``begin_operation``, answering ``proceed`` with one key the test did not choose."""

    def __init__(self, key: str) -> None:
        self.key = key

    async def begin_operation(self, *_: Any, **__: Any) -> LedgerDecision:
        return LedgerDecision(key=self.key, action="proceed", entry=None, pending_action_id=None)


@pytest.mark.parametrize(
    ("tool", "operation", "target"),
    [
        ("agents.update_draft", "updateAgentDraft", "agent"),
        ("agents.add_tool", "updateAgentDraft", "agent"),
        ("workflows.add_node", "updateWorkflowDraft", "workflow"),
    ],
)
async def test_a_draft_write_carries_the_key_begin_operation_answered(
    box: Box, tool: str, operation: str, target: str
) -> None:
    """M09 *Changing a target that has been published*: the draft PATCH carries, as
    ``Idempotency-Key``, the exact key ``begin_operation`` answered for this call, as an engine
    hands it on (``ToolCall.idempotency_key``); the reads and the change record do not."""
    if target == "agent":
        args: dict[str, Any] = {"agent_id": box.api.add_agent()}
        args |= (
            {"changes": {"prompt": "be brief"}}
            if tool == "agents.update_draft"
            else {"tool_id": "gmail.send"}
        )
    else:
        args = {
            "workflow_id": box.api.add_workflow(),
            "node_id": "go",
            "kind": {"slug": "trigger.manual", "version": 1},
            "mode": "all_items",
        }
    answered = "opk_" + tool.replace(".", "_") + "_7f3a"
    pin = ToolPin(
        package=PACKAGE_NAME,
        package_version="0.1.0",
        tool_id=tool,
        schema_version=SCHEMA[tool],
        identity_digest=IDENTITY,
    )
    call = ToolCall(tool_id=tool, schema_version=SCHEMA.get(tool, 1), input=args)
    decision = await Ledger(_AnsweringLedger(answered)).begin("step-1", 0, pin, call)  # type: ignore[arg-type]
    result = await box.executor.execute(call.model_copy(update={"idempotency_key": decision.key}))
    assert result.error is None, result.error
    patches = [r for r in box.api.requests if r.operation == operation]
    assert len(patches) == 1 and patches[0].method == "PATCH"
    assert patches[0].headers.get("idempotency-key") == answered
    others = [r for r in box.api.requests if r.operation != operation]
    assert others and all("idempotency-key" not in r.headers for r in others)


async def test_a_draft_write_without_a_key_sends_none(box: Box) -> None:
    """A call that came without a ledger key sends no ``Idempotency-Key`` of its own making."""
    agent = box.api.add_agent()
    result = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "x"})
    assert result.error is None
    patch = next(r for r in box.api.requests if r.operation == "updateAgentDraft")
    assert "idempotency-key" not in patch.headers


# ---------------------------------------------------------------- OpenAgenticFramework#627

UNKNOWN = (
    "the outcome is unknown: the platform may have saved this; check before retrying "
    "(read the target or its pending actions first) ({})"
)


@pytest.mark.parametrize(
    "status,code,shown",
    [
        (503, "upstream.gone_quiet", "platform.unavailable"),
        (503, "platform.unavailable", "platform.unavailable"),
        (500, "platform.internal", "platform.internal"),
    ],
    ids=["unknown-503", "known-503", "known-500"],
)
async def test_a_request_tool_write_answered_5xx_is_an_unknown_outcome_result_not_an_exit(
    box: Box, status: int, code: str, shown: str
) -> None:
    """A request tool's write answered 5xx, code known or not, is that call's error result saying
    the platform may have saved it, and the run goes on. Before #627 it raised and the box exited
    70. The text tells the model to re-read before retrying; the field and its code are what the
    engine reads (OpenAgenticFramework#629). The line shown for the call keeps the API's code."""
    agent = box.api.add_agent(tested=True)
    box.api.fail_next("createPendingAction", code, status=status)
    result = await box.run("agents.request_publish", agent_id=agent)
    assert result.error is not None, result
    assert (result.outcome_unknown, result.error.code) == (True, "tool.outcome_unknown")
    assert result.error.message == UNKNOWN.format(f"http {status}")
    assert box.lines()[-1]["error"] == {"code": shown}
    listed = await box.run("agents.list")
    assert listed.error is None and box.api.operations()[-1] == "listAgents"


async def test_a_write_refused_429_is_a_plain_error(box: Box) -> None:
    """A 4xx the platform wrote means it did not take the write: a plain error, not unknown."""
    agent = box.api.add_agent(tested=True)
    box.api.fail_next("createPendingAction", "never.declared", status=429)
    result = await box.run("agents.request_publish", agent_id=agent)
    assert result.error is not None
    assert result.error.code == "platform.unavailable"
    assert result.error.message == "the platform could not complete the request (http 429)"
    assert result.outcome_unknown is False


async def test_a_read_answered_5xx_is_a_plain_error(box: Box) -> None:
    box.api.fail_next("listAgents", "upstream.gone_quiet", status=503)
    result = await box.run("agents.list")
    assert result.error is not None
    assert result.error.code == "platform.unavailable"
    assert result.error.message == "the platform could not complete the request (http 503)"
    assert result.outcome_unknown is False


@pytest.mark.parametrize("status", [409, 503])
async def test_an_answer_naming_the_unknown_outcome_code_never_raises(
    box: Box, status: int
) -> None:
    """The kernel admits the code only with the field. A refusal that names it is a plain failure,
    a read tool's 5xx too, and neither raises out of ``execute``."""
    tool, operation, args = (
        (
            "agents.request_publish",
            "createPendingAction",
            {"agent_id": box.api.add_agent(tested=True)},
        )
        if status == 409
        else ("agents.list", "listAgents", {})
    )
    box.api.fail_next(operation, "tool.outcome_unknown", status=status)
    result = await box.run(tool, **args)
    assert result.outcome_unknown is False
    assert result.error is not None and result.error.code == "platform.internal"


async def test_a_read_tool_that_posts_never_reports_an_unknown_outcome(box: Box) -> None:
    """``workflows.check_expression`` posts and is a read tool: it has no effect to ask about, so
    its call answered 503 is a plain error (M05, OpenAgenticFramework#629)."""
    descriptor = next(d for d in _descriptors() if d.tool_id == "workflows.check_expression")
    assert descriptor.effect == "read"
    box.api.fail_next("checkExpression", "upstream.gone_quiet", status=503)
    result = await box.run("workflows.check_expression", expression="1 + 1")
    assert result.error is not None and result.error.code == "platform.unavailable"
    assert result.outcome_unknown is False


async def test_a_write_that_timed_out_is_an_unknown_outcome_result(box: Box) -> None:
    agent = box.api.add_agent(tested=True)
    box.api.drops.append("createPendingAction")
    result = await box.run("agents.request_publish", agent_id=agent)
    assert result.error is not None
    assert (result.outcome_unknown, result.error.code) == (True, "tool.outcome_unknown")
    assert result.error.message == UNKNOWN.format("no answer")


async def test_a_write_answered_a_bare_proxy_5xx_is_an_unknown_outcome_result() -> None:
    """A proxy's 502 with no platform envelope: nobody said what happened to the write."""
    import httpx

    from oaf_box.agent.client import BoxClient, new_http_client
    from oaf_box.agent.errors import Unreachable

    api = FakeAssistantApi()

    async def bare(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return await api._handle(request)
        return httpx.Response(502, text="<html>bad gateway</html>")

    proxied = BoxClient(api.client().tokens, new_http_client(httpx.MockTransport(bare)))
    with pytest.raises(Unreachable) as caught:
        await proxied.call("POST", "/v1/pending-actions", body={})
    assert caught.value.code is None and caught.value.status == 502
    executor = AssistantToolExecutor(
        proxied,
        conversation_id=CONVERSATION_ID,
        mode="build_workflow",
        descriptors=_descriptors(),
    )
    result = await executor.execute(
        ToolCall(
            tool_id="agents.request_publish",
            schema_version=SCHEMA["agents.request_publish"],
            input={"agent_id": api.add_agent()},
        )
    )
    assert result.error is not None
    assert (result.outcome_unknown, result.error.code) == (True, "tool.outcome_unknown")
    assert result.error.message == UNKNOWN.format("http 502")


async def test_an_answered_5xx_keeps_its_code_on_unreachable() -> None:
    """Retryable statuses are unchanged: still ``Unreachable``, now carrying the code."""
    import httpx

    from oaf_box.agent.client import BoxClient, new_http_client
    from oaf_box.agent.errors import Unreachable

    def answered(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "upstream.gone_quiet", "message": "x"}})

    client = BoxClient(
        FakeAssistantApi().client().tokens, new_http_client(httpx.MockTransport(answered))
    )
    with pytest.raises(Unreachable) as caught:
        await client.call("GET", "/v1/agents")
    assert caught.value.status == 503 and caught.value.code == "upstream.gone_quiet"
