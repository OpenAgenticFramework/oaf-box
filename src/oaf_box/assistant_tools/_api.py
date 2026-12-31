# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""What every assistant tool shares: its steps, the one public operation each step calls, and its
failures.

**Standard library only**: this module is packed into the signed ``oaf/assistant`` wheel with the
tool modules, like ``oaf_box.builtin._route`` is packed into ``oaf/builtin``.

A tool never builds a request of its own. It names a **step** (a key of ``STEPS``, the kernel's
``ASSISTANT_TOOLS``: a section 3 tool name, or ``<tool>.<step>`` for a second call the tool makes),
and ``Ctx.call`` turns that into the one public operation the step wraps, with the method and path
of ``OPERATIONS``. So a tool can reach only the operations its own steps name, each step is one
call, and nothing here can call an operation outside the assistant run's ``allowed_operations``
(R12, R20). The call itself is made by whoever built the ``Ctx`` (the box's executor, under the
run's own credential); a tool never sees a token.
"""

import json
import re
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "CALL_AGAIN",
    "INPUT_NOT_APPROVED",
    "OPERATIONS",
    "LEDGER_KEYED",
    "RECORD_STEP",
    "STEPS",
    "Answer",
    "Ctx",
    "Failure",
    "OutcomeUnknown",
    "READ_THE_TEST_FIRST",
    "Send",
    "TEST_NOT_STARTED",
    "approved_body",
    "approved_by",
    "as_dict",
    "not_started",
    "pick",
    "read_the_test",
]

#: Each tool and tool step -> the one public operation it wraps (M15 section 3, *Tool steps*;
#: the kernel's ``ASSISTANT_TOOLS``, ``API_TOOLS`` and ``MODEL_TOOLS``, which
#: ``tests/assistant_tools`` holds this equal to).
STEPS: dict[str, str] = {
    "agents.list": "listAgents",
    "agents.get": "getAgent",
    "agents.get.version": "getAgentVersion",
    "agents.create": "createAgent",
    "agents.update_draft": "updateAgentDraft",
    "agents.add_tool": "updateAgentDraft",
    "agents.remove_tool": "updateAgentDraft",
    "agents.lock": "acquireAgentLock",
    "agents.lock.renew": "renewAgentLock",
    "agents.lock.release": "releaseAgentLock",
    "tools.find": "listTools",
    "tools.describe": "getTool",
    "tools.describe.version": "getToolVersion",
    "connections.list": "listConnections",
    "connections.list.kinds": "listConnectionKinds",
    "connections.request_setup": "createPendingAction",
    "connections.request_setup.status": "getPendingAction",
    "agents.request_test_run": "createPendingAction",
    "agents.request_test_run.status": "getPendingAction",
    "agents.request_test_run.confirmed": "startAgentTestRun",
    "agents.request_publish": "createPendingAction",
    "agents.request_publish.status": "getPendingAction",
    "agents.request_publish.confirmed": "publishAgent",
    "runs.get": "getRun",
    "runs.get.list": "listRuns",
    "runs.events": "listRunEvents",
    "onboarding.ask": "saveOnboardingProfile",
    "onboarding.save_profile": "saveOnboardingProfile",
    "assistant.record_change": "recordAssistantChange",
    # Phase 4 (P4S-34): the kernel's ``WORKFLOW_TOOLS``.
    "workflows.create": "createWorkflow",
    "workflows.get": "getWorkflow",
    "workflows.add_node": "updateWorkflowDraft",
    "workflows.remove_node": "updateWorkflowDraft",
    "workflows.update_node": "updateWorkflowDraft",
    "workflows.connect_nodes": "updateWorkflowDraft",
    "workflows.disconnect": "updateWorkflowDraft",
    "workflows.set_mapping": "updateWorkflowDraft",
    "workflows.check_expression": "previewExpression",
    "workflows.check_expression.check": "checkExpression",
    "node_kinds.list": "listNodeKinds",
    "recipes.find": "listRecipes",
    "workflows.lock": "acquireWorkflowLock",
    "workflows.lock.renew": "renewWorkflowLock",
    "workflows.lock.release": "releaseWorkflowLock",
    "workflows.request_test_run": "createPendingAction",
    "workflows.request_test_run.status": "getPendingAction",
    "workflows.request_test_run.confirmed": "startWorkflowTestRun",
    "workflows.request_publish": "createPendingAction",
    "workflows.request_publish.status": "getPendingAction",
    "workflows.request_publish.confirmed": "publishWorkflow",
    "workflows.request_triggers": "createPendingAction",
    "workflows.request_triggers.status": "getPendingAction",
    "workflows.request_triggers.start": "startWorkflowTriggers",
    "workflows.request_triggers.stop": "stopWorkflowTriggers",
    # Web APIs (OpenAgenticFramework#598, part B): the kernel's ``API_TOOLS``, declared there but
    # not yet joined to ``ASSISTANT_TOOLS``. The box ships them first, so no run is offered a tool
    # this package lacks; a run's ``allowed_operations`` reaches them once the kernel lists them.
    "tools.find.catalogue": "listApiCatalogue",
    "apis.describe": "getApiCatalogueEntry",
    "apis.request_add": "createPendingAction",
    "apis.request_add.status": "getPendingAction",
    "apis.request_add.confirmed": "importApiFromCatalogue",
    # The model list (OpenAgenticFramework#653): the kernel's ``MODEL_TOOLS``, shipped before the
    # kernel lists them, as the web API tools were.
    "providers.list_models": "listModels",
    "providers.list_models.providers": "listProviders",
}

#: The step every changing tool records its change through (R19), never the model.
RECORD_STEP = "assistant.record_change"

#: The draft writes that carry the call's ledger key as ``Idempotency-Key`` (M09 section 2,
#: *Changing a target that has been published*): M06 / M08 admit a risky write to an ever-published
#: target only with the key of a gate entry a person approved.
LEDGER_KEYED: frozenset[str] = frozenset({"updateAgentDraft", "updateWorkflowDraft"})

#: Each wrapped operation's method and path (M06, M05, M09, M15, phase 4's M08 section 3 and M05's
#: API catalogue).
OPERATIONS: dict[str, tuple[str, str]] = {
    "listAgents": ("GET", "/v1/agents"),
    "getAgent": ("GET", "/v1/agents/{agent_id}"),
    "getAgentVersion": ("GET", "/v1/agents/{agent_id}/versions/{version}"),
    "createAgent": ("POST", "/v1/agents"),
    "updateAgentDraft": ("PATCH", "/v1/agents/{agent_id}"),
    "acquireAgentLock": ("POST", "/v1/agents/{agent_id}/lock"),
    "renewAgentLock": ("PUT", "/v1/agents/{agent_id}/lock"),
    "releaseAgentLock": ("DELETE", "/v1/agents/{agent_id}/lock"),
    "startAgentTestRun": ("POST", "/v1/agents/{agent_id}/test-runs"),
    "publishAgent": ("POST", "/v1/agents/{agent_id}/publish"),
    "listTools": ("GET", "/v1/tools"),
    "getTool": ("GET", "/v1/tools/{tool_id}"),
    "getToolVersion": ("GET", "/v1/tools/{tool_id}/versions/{schema_version}"),
    "listConnections": ("GET", "/v1/connections"),
    "listConnectionKinds": ("GET", "/v1/connection-kinds"),
    "createPendingAction": ("POST", "/v1/pending-actions"),
    "getPendingAction": ("GET", "/v1/pending-actions/{action_id}"),
    "getRun": ("GET", "/v1/runs/{run_id}"),
    "listRuns": ("GET", "/v1/runs"),
    "listRunEvents": ("GET", "/v1/runs/{run_id}/events"),
    "saveOnboardingProfile": ("PUT", "/v1/assistant/profile"),
    "recordAssistantChange": ("POST", "/v1/assistant/conversations/{conversation_id}/changes"),
    # M08 (phase 4)
    "createWorkflow": ("POST", "/v1/workflows"),
    "getWorkflow": ("GET", "/v1/workflows/{workflow_id}"),
    "updateWorkflowDraft": ("PATCH", "/v1/workflows/{workflow_id}"),
    "acquireWorkflowLock": ("POST", "/v1/workflows/{workflow_id}/lock"),
    "renewWorkflowLock": ("PUT", "/v1/workflows/{workflow_id}/lock"),
    "releaseWorkflowLock": ("DELETE", "/v1/workflows/{workflow_id}/lock"),
    "previewExpression": ("POST", "/v1/expressions/preview"),
    "checkExpression": ("POST", "/v1/expressions/check"),
    "listNodeKinds": ("GET", "/v1/node-kinds"),
    "listRecipes": ("GET", "/v1/recipes"),
    "startWorkflowTestRun": ("POST", "/v1/workflows/{workflow_id}/test-runs"),
    "publishWorkflow": ("POST", "/v1/workflows/{workflow_id}/publish"),
    "startWorkflowTriggers": ("POST", "/v1/workflows/{workflow_id}/triggers/start"),
    "stopWorkflowTriggers": ("POST", "/v1/workflows/{workflow_id}/triggers/stop"),
    # M05 API catalogue (OpenAgenticFramework#598)
    "listApiCatalogue": ("GET", "/v1/api-catalogue"),
    "getApiCatalogueEntry": ("GET", "/v1/api-catalogue/{slug}"),
    "importApiFromCatalogue": ("POST", "/v1/api-catalogue/{slug}/import"),
    # M04's catalogue (OpenAgenticFramework#653)
    "listModels": ("GET", "/v1/models"),
    "listProviders": ("GET", "/v1/providers"),
}


class Failure(Exception):
    """A failure the tool means: ``code`` is a catalogued error code, ``str(exc)`` fixed text."""

    def __init__(
        self, code: str, message: str = "", *, details: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        #: The refusal's ``details`` as the API sent them, for the tool to read; never shown.
        self.details: dict[str, Any] = dict(details or {})


class OutcomeUnknown(Failure):
    """A write that may have reached the platform and got no answer saying what happened: a
    timeout, a lost connection, a 5xx, or an answer this box could not read
    (OpenAgenticFramework#627). It is the call's error result like any ``Failure``, and its message
    tells the model to read the state before trying again, because the write may have landed."""


@dataclass(frozen=True)
class Answer:
    """One operation's answer: its decoded JSON body (``None`` for 204) and the ``X-Request-ID``
    the API gave it, the forward call's reference a change is recorded by (R19)."""

    body: Any
    request_id: str | None = None


#: ``send(step, method, path, query, body, headers) -> Answer``: made by the executor, under the
#: run's credential. A refusal raises ``Failure`` with the API's code.
Send = Callable[[str, str, str, Mapping[str, str | int], Any, Mapping[str, str]], Awaitable[Answer]]


@dataclass
class Ctx:
    """One tool call's view of the API: the run, its conversation and ``call``."""

    send: Send
    run_id: str
    conversation_id: str
    #: The conversation's mode, from the run's own input, which the platform writes and the model
    #: never does; ``None`` when the input names none.
    mode: str | None
    #: The key ``begin_operation`` answered for this tool call (``ToolCall.idempotency_key``), sent
    #: on the ``LEDGER_KEYED`` writes; ``None`` when the call came without one.
    idempotency_key: str | None = None
    #: Every step this call made, in order (what the log pane shows, one line each).
    steps: list[str] = field(default_factory=list)

    async def call(
        self,
        step: str,
        *,
        path: Mapping[str, str | int] | None = None,
        query: Mapping[str, str | int | None] | None = None,
        body: Any = None,
        if_match: int | None = None,
    ) -> Answer:
        """Make ``step``'s one operation. ``path`` fills the operation's path; every value is
        quoted as one path segment, so an argument cannot reach another path."""
        operation = STEPS[step]
        method, template = OPERATIONS[operation]
        params = {k: urllib.parse.quote(str(v), safe="") for k, v in (path or {}).items()}
        try:
            url = template.format(**params)
        except KeyError:
            raise Failure("tool.input_invalid", "a required identifier is missing") from None
        if any(not v for v in params.values()):
            raise Failure("tool.input_invalid", "an identifier is empty")
        sent_query = {k: v for k, v in (query or {}).items() if v is not None}
        headers = {"If-Match": str(if_match)} if if_match is not None else {}
        if self.idempotency_key is not None and operation in LEDGER_KEYED:
            headers["Idempotency-Key"] = self.idempotency_key
        self.steps.append(step)
        return await self.send(step, method, url, sent_query, body, headers)


def pick(args: Mapping[str, Any], *names: str) -> dict[str, Any]:
    """The given ``names`` of ``args`` that are present."""
    return {n: args[n] for n in names if n in args}


def as_dict(value: Any) -> dict[str, Any]:
    """``value`` when it is an object, else an empty one."""
    return value if isinstance(value, dict) else {}


#: Who approved an action, as a request tool tells the model (OpenAgenticFramework#611), from the
#: action's ``answered_by_kind``: ``setting`` is M9 approving it at creation for the workspace's
#: *Act without asking* or a build conversation's own rule (a first build, or *Build and publish
#: without asking*), with nobody asked; every other approval was a person's.
APPROVED_AUTOMATICALLY = (
    "Approved automatically when it was asked for: the workspace's Act without asking setting or "
    "this build's own rule approved it, and nobody was asked. Do not tell the person it waits for "
    "their approval, and do not say they approved it."
)
APPROVED_BY_PERSON = "A person approved it."
#: What an action approved at creation adds: the call is still made by calling the tool again.
CALL_AGAIN = "Call this tool again now with this action_id to make the call."
#: What a confirmed test run's ``done`` adds (OpenAgenticFramework#750): ``done`` means the run
#: *started*. Read as "passed", it let the assistant ask to publish, and write a result on the
#: card, before it had read the run (measured on the owner's tester: "60 books", unread).
READ_THE_TEST_FIRST = (
    "The test run has started and has not finished. Before you say anything about it or ask to "
    "publish, read its result with runs.get, with its run_id and wait_s. In a publish request, say "
    "only what that result showed."
)
#: What a test run request adds before its call is made: no run exists yet. Measured on 7 Dec
#: 2026: answered ``approved``, the assistant looked for the run with ``runs.get`` instead of
#: calling again, found none, and told the person the test had started.
TEST_NOT_STARTED = (
    "No test run exists yet: it starts only when you call this tool again with this action_id, "
    "and that answer gives its run_id."
)


#: A confirming call whose test input is not the approved one.
INPUT_NOT_APPROVED = (
    "the test input is not the one the person approved: call again with this action_id and leave "
    "input out to run the approved test, or ask for a new test run with the new input"
)


def not_started(binding: str | None) -> str:
    """What an approved test run request (one with a ``binding``) adds: no run exists yet."""
    return f" {TEST_NOT_STARTED}" if binding is not None else ""


def read_the_test(run_id: Any) -> str:
    """``READ_THE_TEST_FIRST`` naming the run to read, when the platform named one."""
    if not isinstance(run_id, str) or not run_id:
        return READ_THE_TEST_FIRST
    return (
        f"The test run {run_id} has started and has not finished. Before you say anything about it "
        f"or ask to publish, read its result with runs.get, with run_id {run_id} and wait_s 60. In "
        "a publish request, say only what that result showed."
    )


#: A test run card's input line and the digest line after it (``Input: <json>``).
_SHOWN_BODY = re.compile(r"^Input: (\{.*\})\nRequest digest: sha256:([0-9a-f]{64})$", re.MULTILINE)


def approved_body(
    description: Any, fields: tuple[str, ...], digest: Callable[[dict[str, Any]], str]
) -> dict[str, Any] | None:
    """The test run body a card bound, read back from its ``Input:`` line: only ``fields``, and
    only when their ``digest`` is the card's digest line. ``None`` when the line is not there,
    was shortened for the card, or does not match.

    Measured on 7 Dec 2026: after an approval the assistant called again with the action id and
    no input, so the digest of an empty input was compared, and the approved test was refused as
    "not the one the person approved", twice."""
    if not isinstance(description, str):
        return None
    for shown, bound in _SHOWN_BODY.findall(description):
        try:
            body = json.loads(shown)
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        kept = pick(body, *fields)
        if digest(kept) == bound:
            return kept
    return None


def approved_by(action: Mapping[str, Any]) -> dict[str, str]:
    """``approved_by`` (``automatically`` or ``person``) and the ``note`` that says it, for an
    approved action. An answer kind this does not know is a person's: M9 stores ``setting`` for
    every approval nobody gave, so anything else was given by someone."""
    if action.get("answered_by_kind") == "setting":
        return {"approved_by": "automatically", "note": APPROVED_AUTOMATICALLY}
    return {"approved_by": "person", "note": APPROVED_BY_PERSON}
