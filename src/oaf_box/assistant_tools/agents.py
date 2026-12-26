# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The agent tools: read, create and change drafts, hold the edit lock, and ask a person to approve
a test run or a publish (M15 section 3 and rules 4-5; M06 section 3).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

**Changing a draft** (``agents.update_draft``, ``agents.add_tool``, ``agents.remove_tool``): every
one re-reads the draft first (``agents.get``), so a hand edit made since the last turn is what the
change starts from (rule 4), and writes with ``If-Match`` = the revision it read. A write that loses
the race (``agent.stale_draft``) re-reads and is tried **once** more; a second loss is the tool's
failure. After a write succeeds, the change is recorded (``assistant.record_change``). A change
that would change nothing writes nothing and records nothing.

**What the assistant never sets**: ``updateAgentDraft``'s ``tools`` go only through
``agents.add_tool`` and ``agents.remove_tool``, and neither sets ``approval_off`` or
``safe_after_untrusted``: a tool the assistant adds keeps approval on (the default for a
``write_act`` tool), and every tool already on the draft keeps the settings a person gave it.
Turning approval off is a person's edit. Widening a published agent's ``allowed_hosts`` is too:
M6 refuses it from the assistant's run (``agent.confirmation_required``, details naming
``allowed_hosts``).

**Asking for a test run or a publish** (rule 5, R14): the tool never makes either call on its own.
Called without ``action_id`` it re-reads the draft and creates an ``assistant_change`` pending
action for the run, confirming exactly that operation on that agent at the revision it read, and
answers ``waiting_for_approval`` -- or ``approved``, with ``approved_by: automatically``, when M9
approved it at creation (the workspace's *Act without asking*, or this build's own rule), so the
model is never told an action waits for a person when it does not (OpenAgenticFramework#611).
Called again with the action's id, once the run's next input says
a person answered, it reads the action back and makes the confirmed call **only** when the action
is approved, was made for exactly this operation and agent, and is unused, passing its id as
``approved_action_id`` (M06 then uses it up through M9). A publish is sent with ``If-Match`` = the
**approved** revision, and is never retried: a draft that moved since the approval is
``pending_action.changed_since_approval`` from M06, and a new approval is needed (R26).
"""

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

from ._api import (
    CALL_AGAIN,
    INPUT_NOT_APPROVED,
    TEST_NOT_STARTED,
    Answer,
    Ctx,
    Failure,
    approved_body,
    approved_by,
    as_dict,
    not_started,
    pick,
    read_the_test,
)
from .record import record_change
from .runs import NOT_REACHED, card_line, latest_test, needs_a_test, test_refusal

__all__ = [
    "add_tool",
    "create",
    "get",
    "list_agents",
    "lock",
    "remove_tool",
    "request_publish",
    "request_test_run",
    "update_draft",
]

#: The draft fields ``agents.update_draft`` may set: the served ``updateAgentDraft`` fields the
#: assistant builds an agent with, never ``tools`` (only ``add_tool`` / ``remove_tool`` change
#: those). ``examples``, ``output_schema`` and ``allowed_hosts`` joined in oaf-box#60, under its
#: ruling: all three on a draft only; the hosts reach nothing until a person approves the test run
#: or the publish, whose card lists them, and M6 refuses a host the agent's published version
#: lacks and audits each one the assistant adds. Those two checks are M6's, not this module's: a
#: box-side copy would be one more place to drift, and the server's is the one that holds.
#: ``input_schema`` joined for OpenAgenticFramework#601, so the assistant can declare what an agent
#: is given and give a field a default (M06 *Amendments (2026-11-28, OpenAgenticFramework#601)*);
#: oaf-api checks the schema, and admits a non-null one only once #593's rollout turns it on.
#: ``connections`` joined for OpenAgenticFramework#754: without it nothing could name the HTTP
#: connection an agent's ``http.get`` on a path goes through, so an assigned restricted connection
#: was never usable by an agent. Whether the person may use each one and whether a restricted one
#: is assigned to the agent are M5's checks at test and publish (``connection.use_forbidden``,
#: ``connection.not_assigned``), not this module's (M05 #671 item 10: the assistant has no read of
#: a target's assignments).
DRAFT_FIELDS = (
    "name",
    "prompt",
    "guidelines",
    "examples",
    "model",
    "engine",
    "engine_settings",
    "memory",
    "max_run_time",
    "input_schema",
    "output_schema",
    "allowed_hosts",
    "connections",
)
_TARGET = "agent"

#: What the assistant is told when another person is editing the draft by hand (oaf-api#602): its
#: writes take the edit lock themselves (free, lapsed or its user's own), so the only lock that
#: refuses one is another user's live lock. Nothing was written.
LOCKED = (
    "another person is editing this agent by hand right now, so the change was not applied: tell "
    "the person you are helping, and try again only once they say that editor is done"
)


#: What a draft's ``model`` is, said whenever the assistant gets it wrong (OpenAgenticFramework
#: #573).
MODEL_SHAPE = (
    'model must be an object with exactly two fields, "provider_id" (a provider id such as '
    'prv_ followed by 32 hex digits, copied exactly) and "model_name"; a new agent already has '
    "the assistant's own model, so change it only when the person asks, and never clear it"
)
_MODEL_FIELDS = frozenset({"provider_id", "model_name"})

#: What a draft's ``connections`` is, said whenever the assistant sends something else
#: (OpenAgenticFramework#754): measured live, the model named a connection by its name.
CONNECTIONS_SHAPE = (
    "connections must be a list of distinct connection ids, each conn_ followed by 32 hex "
    "digits, copied from connections.list; [] removes them"
)
_CONNECTION_ID = re.compile(r"conn_[0-9a-f]{32}")
#: M6's bound (``MAX_CONNECTIONS``).
MAX_CONNECTIONS = 20


def _check_connections(value: Any) -> None:
    """Before any call, whatever the manifest schema already refused: a list of distinct ids."""
    if (
        not isinstance(value, list)
        or len(value) > MAX_CONNECTIONS
        or not all(isinstance(c, str) and _CONNECTION_ID.fullmatch(c) for c in value)
        or len(set(value)) != len(value)
    ):
        raise Failure("tool.input_invalid", CONNECTIONS_SHAPE)


_PROVIDER_ID = re.compile(r"prv_[0-9a-f]{32}")
_SHOWN_PROVIDERS = 20


def _check_model_shape(model: Any) -> None:
    """Before any call: measured live, the model sent ``{"name": ...}`` and was told only that the
    platform refused the request, so it gave up and the agent kept no model."""
    if (
        not isinstance(model, dict)
        or set(model) != _MODEL_FIELDS
        or not all(isinstance(model[k], str) and model[k].strip() for k in _MODEL_FIELDS)
    ):
        raise Failure("tool.input_invalid", MODEL_SHAPE)


def model_refusal(details: dict[str, Any]) -> str:
    """M6's refusal of a draft ``model`` it does not know, in words the model can correct from:
    which part was wrong, the expected fields, and the ids of the providers that exist (M06
    amendment 2026-11-27). **Ids only, never names**: a provider's name is text a tenant admin
    wrote, and this message goes into the model's conversation as the platform's own words, so a
    name could carry instructions. Only ids of the provider-id shape are repeated."""
    what = (
        "that provider has no model by that name"
        if details.get("reason") == "model_not_found"
        else "no provider has that id"
    )
    shown: list[str] = []
    providers = details.get("providers")
    for entry in providers if isinstance(providers, list) else []:
        if len(shown) == _SHOWN_PROVIDERS:
            break
        pid = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(pid, str) and _PROVIDER_ID.fullmatch(pid):
            shown.append(pid)
    known = "; the provider ids are: " + ", ".join(shown) if shown else ""
    return f"the model was not changed: {what}. {MODEL_SHAPE}{known}"


# ---------------------------------------------------------------- reads


async def list_agents(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    answer = await ctx.call("agents.list", query=pick(args, "state", "q", "limit", "cursor"))
    return _object(answer)


async def get(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """The draft, or one published version when ``version`` is given (``agents.get.version``)."""
    if "version" in args:
        answer = await ctx.call(
            "agents.get.version", path={"agent_id": args["agent_id"], "version": args["version"]}
        )
        return {"version": _object(answer)}
    return {"agent": _object(await ctx.call("agents.get", path={"agent_id": args["agent_id"]}))}


#: A schema whose ``properties`` holds something that is not a schema (an RSS workflow build, 8 Dec
#: 2026: ``required`` written inside ``properties``). The API answered only ``request.validation``,
#: and the assistant dropped the output schema, so the agent's answers lost their shape.
PROPERTY_SHAPE = (
    "{where} is not a schema: each entry of properties is a field name with its own schema "
    'object. "required" is a list of field names beside "properties", never inside it, e.g. '
    '{{"type": "object", "properties": {{"title": {{"type": "string"}}}}, "required": ["title"]}}'
)


def _check_properties(schema: dict[str, Any], where: str) -> None:
    """Refuses a schema, at any depth of ``properties`` and ``items``, with a property that is not
    a schema object."""
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, sub in properties.items():
            if not isinstance(sub, dict):
                raise Failure(
                    "tool.input_invalid", PROPERTY_SHAPE.format(where=f"{where}.properties.{name}")
                )
            _check_properties(sub, f"{where}.properties.{name}")
    items = schema.get("items")
    if isinstance(items, dict):
        _check_properties(items, f"{where}.items")


# ---------------------------------------------------------------- writes


async def create(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """``createAgent``: a new draft, whose lock the caller holds (M06), then its record."""
    answer = await ctx.call("agents.create", body=pick(args, "name", "specialisation"))
    agent = _object(answer)
    agent_id, revision = _identity(agent)
    change = await record_change(
        ctx,
        answer,
        operation_id="createAgent",
        target_kind=_TARGET,
        target_id=agent_id,
        revision_after=revision,
    )
    return {"agent": agent, "changed": True, "change": change}


#: Said when ``changes`` carries ``tools`` (OpenAgenticFramework#67: a change of ``allowed_hosts``
#: and ``tools`` together was refused as a field the schema does not name, and the assistant went on
#: to send every field on its own). Only ``tools`` has to go apart.
TOOLS_APART = (
    "nothing was changed: tools is not set here. Add or remove each tool with agents.add_tool or "
    "agents.remove_tool, and send all the other fields again in one agents.update_draft"
)


def input_hint(tool_id: str, args: dict[str, Any]) -> str | None:
    """What to do instead, for an input the manifest schema refused, when there is one to say."""
    changes = args.get("changes")
    if tool_id == "agents.update_draft" and isinstance(changes, dict) and "tools" in changes:
        return TOOLS_APART
    return None


async def update_draft(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    changes = args.get("changes")
    # Checked here, before any call, whatever the manifest schema already refused: only the
    # draft fields of ``DRAFT_FIELDS``. ``tools`` (and with it ``approval_off`` and
    # ``safe_after_untrusted``) and any other key are never the assistant's to set.
    if (
        not isinstance(changes, dict)
        or not changes
        or any(key not in DRAFT_FIELDS for key in changes)
    ):
        raise Failure("tool.input_invalid", "only the agent's draft fields can be changed")
    if "model" in changes:
        # ``null`` too: clearing the model leaves an agent that cannot answer, and that is the
        # person's edit, never the assistant's (OpenAgenticFramework#573).
        _check_model_shape(changes["model"])
    if "connections" in changes:
        _check_connections(changes["connections"])
    for field in ("output_schema", "input_schema"):
        if isinstance(changes.get(field), dict):
            _check_properties(changes[field], field)

    def body(agent: dict[str, Any]) -> dict[str, Any] | None:
        moved = {k: v for k, v in changes.items() if agent.get(k) != v}
        return moved or None

    return await _change_draft(ctx, "agents.update_draft", args["agent_id"], body)


async def add_tool(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    wanted: dict[str, Any] = {"tool_id": args["tool_id"]}
    if "schema_version" in args:
        wanted["schema_version"] = args["schema_version"]

    def body(agent: dict[str, Any]) -> dict[str, Any] | None:
        tools = _tools(agent)
        for tool in tools:
            if tool["tool_id"] == wanted["tool_id"]:
                if wanted.get("schema_version", tool.get("schema_version")) == tool.get(
                    "schema_version"
                ):
                    return None  # already there at that version: nothing to change
                tool["schema_version"] = wanted["schema_version"]
                return {"tools": tools}
        return {"tools": [*tools, wanted]}

    return await _change_draft(ctx, "agents.add_tool", args["agent_id"], body)


async def remove_tool(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    def body(agent: dict[str, Any]) -> dict[str, Any] | None:
        tools = _tools(agent)
        kept = [t for t in tools if t["tool_id"] != args["tool_id"]]
        return {"tools": kept} if len(kept) != len(tools) else None

    return await _change_draft(ctx, "agents.remove_tool", args["agent_id"], body)


async def lock(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """``acquire`` (``agents.lock``), ``renew`` (``agents.lock.renew``) or ``release``
    (``agents.lock.release``) the draft's edit lock: one call."""
    step = {"acquire": "agents.lock", "renew": "agents.lock.renew"}.get(
        args["action"], "agents.lock.release"
    )
    answer = await ctx.call(step, path={"agent_id": args["agent_id"]})
    if step == "agents.lock.release":
        return {"held": False}
    return {"held": True, "lock": _object(answer)}


#: Said when a change lands on the draft of an agent that has a published version (an RSS workflow
#: build, 8 Dec 2026: after adding rss.read the assistant said the agent was updated, never asked
#: to publish it, and each workflow test ran the old version).
DRAFT_ONLY = (
    "Saved to the draft only: published version {version}, which workflows and runs use, does "
    "not have it. Call agents.request_publish with agent_id {agent} when the draft is ready."
)


async def _change_draft(
    ctx: Ctx,
    step: str,
    agent_id: str,
    body_for: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any]:
    """Read once, write with ``If-Match``, and **refuse rather than recompute** if the draft moved.

    **Why there is no retry here any more.** This used to re-read and call ``body_for`` again on
    ``agent.stale_draft``, then write the *new* body at the *new* revision. Where a call waits for a
    person -- and an assistant's write/act calls do (M09's approval gate) -- that can silently apply
    a change nobody approved: the person was shown the body computed against revision N, and the
    retry sends one computed against revision N+1. ``body_for`` is a diff against the draft it is
    given, so **the two may differ** -- not always, and a round was right to catch the stronger
    claim that stood here: another writer touching an unrelated field leaves the diff identical.
    The point is that this layer cannot tell the two cases apart, and a silent retry decides for the
    person in both.

    A draft that moved is now a conflict the assistant is told about and can re-propose from.

    **The cost, which is real and deliberate.** A benign race that used to resolve itself now
    surfaces, for all three callers: another writer touching metadata stops a ``update_draft`` of
    the prompt, a prompt edit stops an ``add_tool``, a description edit stops a ``remove_tool``.
    Each becomes a conflict the assistant must re-propose from. That is the trade -- availability
    for not applying an unapproved body -- and it is worth naming rather than discovering.

    **This is not the fix for the approval loop measured on glue#76** (oaf-orchestrator#135). The
    ledger's key is ``operation_key(run_id, step_id, item_index)`` -- a pure function of the intent
    the engine hands in -- so nothing this function computes can affect whether an approval matches.
    That defect is the engine allocating a new item from fresh model output on resume instead of
    re-issuing the approved one. This change stands on its own and must not be read as that fix.
    """
    agent = _object(await ctx.call("agents.get", path={"agent_id": agent_id}))
    _, revision = _identity(agent)
    body = body_for(agent)
    if body is None:
        return {"agent": agent, "changed": False}
    try:
        answer = await ctx.call(step, path={"agent_id": agent_id}, body=body, if_match=revision)
    except Failure as failure:
        if failure.code == "agent.stale_draft":
            raise Failure(
                "agent.stale_draft",
                "the draft moved while this change was waiting, so it was not applied: read the "
                "agent again and propose the change against what it says now",
            ) from failure
        if failure.code == "agent.locked":
            raise Failure("agent.locked", LOCKED) from failure
        if failure.code == "request.validation" and failure.details.get("field") == "model":
            raise Failure("request.validation", model_refusal(failure.details)) from failure
        raise
    changed = _object(answer)
    _, revision_after = _identity(changed)
    change = await record_change(
        ctx,
        answer,
        operation_id="updateAgentDraft",
        target_kind=_TARGET,
        target_id=agent_id,
        revision_after=revision_after,
    )
    out: dict[str, Any] = {"agent": changed, "changed": True, "change": change}
    live = changed.get("current_version")
    if isinstance(live, int) and not isinstance(live, bool):
        out["note"] = DRAFT_ONLY.format(version=live, agent=agent_id)
    return out
    raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises


# ---------------------------------------------------------------- requests for a person


#: Said when a used publish approval is given again while the draft has changed since (an RSS
#: workflow build, 8 Dec 2026: the assistant reused the old action id after editing the agent, read
#: "already_used" as published, and waited for a publish nobody had been asked for).
USED_BEFORE_CHANGES = (
    "That approval was already used to publish version {version}. The draft has changed since "
    "and no publish of it is pending: call agents.request_publish without action_id to ask again."
)


#: A confirmed publish refused because the draft changed after the approval (a build on 8 Dec 2026:
#: the assistant edited the agent while its publish waited, then read the refusal as published).
STALE_PUBLISH = (
    "Nothing was published: the draft changed after this approval, and a publish only publishes "
    "what was approved. Make no more changes, then call agents.request_publish without action_id "
    "to ask again."
)


#: The line of a test run's pending action that binds its input.
BINDING_PREFIX = "Request digest: sha256:"
_BINDING = re.compile(r"^Request digest: sha256:([0-9a-f]{64})$", re.MULTILINE)
_SHOWN_INPUT_CHARS = 1500
#: Why a test run with no input is not asked for.
NO_TEST_INPUT = (
    'input is missing: give what the test sends the agent, as {"message": "<what the person '
    'asked to test with>"}, or {} for an agent that needs no input'
)


def request_digest(body: dict[str, Any]) -> str:
    """SHA-256 of a test run's ``input`` as canonical JSON. ``thread_key`` stays in the digested
    form as ``null``, so an input's digest is what it was before the tool stopped taking one."""
    canonical = json.dumps(
        {"input": body.get("input"), "thread_key": body.get("thread_key")},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def request_test_run(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """A test-run approval binds its input: the pending action shows the input and carries its
    digest, and the confirmed call is made only with input whose digest is that one.
    ``ConfirmedCall`` admits no extra field (the kernel type forbids one), so the digest travels in
    the action's description, which only its creating run and a person write.

    A new request names its input: without one the test run got none, and the agent's model
    made up what to work on.

    No ``thread_key``: the platform refuses one on an assistant's test run (a test run is one turn
    on a snapshot and opens no thread). Measured on 8 Dec 2026: the tool offered it, the model sent
    it, the approval bound it, and every confirmed call was refused ``request.validation``."""
    if "action_id" not in args and "input" not in args:
        raise Failure("tool.input_invalid", NO_TEST_INPUT)
    body = {"input": args.get("input", {})}
    return await _request(
        ctx,
        "agents.request_test_run",
        "startAgentTestRun",
        args,
        subject="Run a test of this agent",
        confirmed_body=body,
        if_match=False,
        binding=request_digest(body),
    )


async def request_publish(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    return await _request(
        ctx,
        "agents.request_publish",
        "publishAgent",
        args,
        subject="Publish this agent",
        confirmed_body={},
        if_match=True,
    )


async def _request(
    ctx: Ctx,
    tool: str,
    operation: str,
    args: dict[str, Any],
    *,
    subject: str,
    confirmed_body: dict[str, Any],
    if_match: bool,
    binding: str | None = None,
) -> dict[str, Any]:
    agent_id = args["agent_id"]
    action_id = args.get("action_id")
    if action_id is None:
        agent = _object(await ctx.call("agents.get", path={"agent_id": agent_id}))
        _, revision = _identity(agent)
        name = agent.get("name") if isinstance(agent.get("name"), str) else agent_id
        test: dict[str, Any] | None = None
        if operation == "publishAgent":
            # OpenAgenticFramework#750: no card until the draft's latest test run has ended and
            # succeeded, and the card says only what the platform read about that run.
            test = await latest_test(ctx, _TARGET, agent_id)
            refusal = test_refusal(test, kind=_TARGET, required=needs_a_test(ctx.mode), step="ask")
            if refusal is not None:
                return {"status": "test_not_passed", **_test_run(test), "note": refusal}
            description = f"{subject} at revision {revision}.\n\n{card_line(test)}"
        else:
            description = args.get("reason") or f"{subject} at revision {revision}."
        if binding is not None:
            shown = json.dumps(confirmed_body, sort_keys=True, ensure_ascii=False)
            if len(shown) > _SHOWN_INPUT_CHARS:
                shown = shown[:_SHOWN_INPUT_CHARS] + "..."
            description = f"{description}\n\nInput: {shown}\n{BINDING_PREFIX}{binding}"
        created = _object(
            await ctx.call(
                tool,
                body={
                    "kind": "assistant_change",
                    "run_id": ctx.run_id,
                    "subject": f"{subject}: {name}",
                    "description": description,
                    "confirms": {
                        "operation_id": operation,
                        "target_kind": _TARGET,
                        "target_id": agent_id,
                        "revision": revision,
                    },
                },
            )
        )
        if created.get("status") == "approved":
            # Approved at creation (M9: the workspace's Act without asking, or this build's own
            # rule; OpenAgenticFramework#611): nothing waits for anybody, so the model must not be
            # told it does. Its call is made by calling again with the id, as after any approval.
            who = approved_by(created)
            return {
                "status": "approved",
                "action_id": _id(created),
                "revision": revision,
                "approved_by": who["approved_by"],
                "note": f"{who['note']} {CALL_AGAIN}{not_started(binding)}",
                **_test_run(test),
            }
        waiting = {
            "status": "waiting_for_approval",
            "action_id": _id(created),
            "revision": revision,
            **_test_run(test),
        }
        if binding is not None:
            waiting["note"] = TEST_NOT_STARTED
        return waiting

    action = _object(await ctx.call(f"{tool}.status", path={"action_id": action_id}))
    confirms = as_dict(action.get("confirms"))
    ours = (
        action.get("id") == action_id
        and action.get("kind") == "assistant_change"
        and confirms.get("operation_id") == operation
        and confirms.get("target_kind") == _TARGET
        and confirms.get("target_id") == agent_id
        # Made by this run exactly: an action naming no run (or another) is never used.
        and action.get("created_by_run") == ctx.run_id
        and isinstance(confirms.get("revision"), int)
    )
    if not ours:
        raise Failure("tool.input_invalid", "that pending action does not confirm this request")
    status = action.get("status")
    if status == "open":
        return {"status": "waiting_for_approval", "action_id": action_id}
    if status != "approved":
        return {"status": status if isinstance(status, str) else "rejected"}
    if action.get("used_at") is not None:
        used: dict[str, Any] = {"status": "already_used", "action_id": action_id}
        if operation == "publishAgent":
            agent = _object(await ctx.call("agents.get", path={"agent_id": agent_id}))
            if agent.get("unpublished_changes") is True:
                used["note"] = USED_BEFORE_CHANGES.format(version=agent.get("current_version"))
        return used
    if operation == "publishAgent":
        # Again before the publish: a test asked for since the approval may still be running or
        # may have failed. The approval is not used, so the same one works once it succeeds.
        latest = await latest_test(ctx, _TARGET, agent_id)
        refusal = test_refusal(
            latest, kind=_TARGET, required=needs_a_test(ctx.mode), step="confirm"
        )
        if refusal is not None:
            return {
                "status": "test_not_passed",
                "action_id": action_id,
                **_test_run(latest),
                "note": refusal,
            }
    if binding is not None:
        text = action.get("description")
        bound = _BINDING.findall(text) if isinstance(text, str) else []
        if "input" not in args:
            # Called again with the action id alone: the test the person approved is run.
            approved = approved_body(text, ("input",), request_digest)
            if approved is not None:
                confirmed_body, binding = approved, request_digest(approved)
        if bound != [binding]:
            raise Failure("tool.input_invalid", INPUT_NOT_APPROVED)
    try:
        answer = await ctx.call(
            f"{tool}.confirmed",
            path={"agent_id": agent_id},
            body={**confirmed_body, "approved_action_id": action_id},
            if_match=confirms["revision"] if if_match else None,
        )
    except Failure as failure:
        if failure.code == "agent.locked":
            # The approval is not used up by a refused call: the same one works after Done.
            raise Failure("agent.locked", LOCKED) from failure
        if failure.code == "agent.stale_draft" and operation == "publishAgent":
            raise Failure("agent.stale_draft", STALE_PUBLISH) from failure
        raise
    result = _object(answer)
    done: dict[str, Any] = {"status": "done", "action_id": action_id, "result": result}
    who = approved_by(action)
    if operation == "startAgentTestRun":
        run_id = result.get("run_id")
        if isinstance(run_id, str) and run_id:
            done["run_id"] = run_id
        who["note"] = f"{who['note']} {read_the_test(run_id)}"
    return {**done, **who}


def _test_run(test: dict[str, Any] | None) -> dict[str, Any]:
    return {} if test is None or test is NOT_REACHED else {"test_run": test}


# ---------------------------------------------------------------- shapes


def _object(answer: Answer) -> dict[str, Any]:
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    return answer.body


def _identity(agent: dict[str, Any]) -> tuple[str, int]:
    agent_id, revision = agent.get("id"), agent.get("revision")
    if not isinstance(agent_id, str) or not isinstance(revision, int) or revision < 1:
        raise Failure("tool.output_invalid", "the API answered an agent with no id or revision")
    return agent_id, revision


def _id(value: dict[str, Any]) -> str:
    found = value.get("id")
    if not isinstance(found, str) or not found:
        raise Failure("tool.output_invalid", "the API answered no id")
    return found


def _tools(agent: dict[str, Any]) -> list[dict[str, Any]]:
    """The draft's tools as ``updateAgentDraft`` takes them back, each with the settings a person
    gave it."""
    tools = agent.get("tools") or []
    if not isinstance(tools, list):
        raise Failure("tool.output_invalid", "the API answered an agent whose tools are no list")
    kept: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("tool_id"), str):
            raise Failure("tool.output_invalid", "the API answered a tool with no id")
        kept.append(pick(tool, "tool_id", "schema_version", "approval_off", "safe_after_untrusted"))
    return kept
