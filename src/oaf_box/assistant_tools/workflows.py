# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The workflow tools: read, create and change a workflow's draft graph, check expressions, hold
the edit lock, and ask a person to approve a test run or a publish (M15 section 3, phase 4, P4S-34;
M08 section 3).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

**Changing the graph** (``workflows.add_node``, ``workflows.update_node``,
``workflows.remove_node``, ``workflows.connect_nodes``, ``workflows.disconnect``,
``workflows.set_mapping``): every one
re-reads the draft first (``workflows.get``), so a hand edit made in the canvas since the last turn
is what the change starts from (rule 4), and sends the **whole changed graph** to
``updateWorkflowDraft`` with ``If-Match`` = the revision it read. A write that loses the race
(``workflow.stale_draft``) re-reads and is tried **once** more; a second loss is the tool's failure.
After a write succeeds, the change is recorded (``assistant.record_change``). A change that would
change nothing writes nothing and records nothing. The tools write nodes and edges only: the canvas
lays the graph out (ADR 0008 point 7), so a node added without a position is put in a plain column.

**Checking an expression** (``workflows.check_expression``, ADR 0003 point 10): M08 alone evaluates.
The tool always asks ``checkExpression`` (``workflows.check_expression.check``) for the problems
and their positions, and, only when the expression has none and the call names an item **by
reference** (a pinned sample, or a run's node), asks ``previewExpression`` for its value. A run's
node is never sent to ``checkExpression``: M9 admits the assistant's run to a run's items only
while ``previewExpression`` is served, so the check parses with no source and the preview is the
check (OpenAgenticFramework#628). It never sends item data: neither operation takes any.

**Asking for a test run or a publish** (rule 5, R14, R20): the tool never makes either call on its
own. Called without ``action_id`` it re-reads the draft and creates an ``assistant_change`` pending
action for the run confirming exactly that operation on that workflow at the revision it read, and
answers ``waiting_for_approval`` -- or ``approved``, with ``approved_by: automatically``, when M9
approved it at creation (the workspace's *Act without asking*, or this build's own rule), so the
model is never told an action waits for a person when it does not (OpenAgenticFramework#611).
Called again with the action's id, it reads the action back and
makes the confirmed call **only** when the action is approved, was made for exactly this operation
and workflow by this run (an action that names no creating run is refused), and is unused, passing
its id as ``approved_action_id`` (M08 uses it up through M9). A publish is sent with ``If-Match`` =
the **approved** revision and never retried. A test run's approval binds its input the way
``agents.request_test_run`` does: the action shows the input and carries its digest, and the
confirmed call is made only with an input of that digest.

**A refused publish says whether it published** (OpenAgenticFramework#562). The confirmed call can
be answered with an error after the version committed (M11 refusing its triggers), so the refusal
is read before it is reported: published, or nothing published and the one next step. A publish
request for a workflow that is already published creates no card: its draft is read-only, so
there is nothing new to approve.

**A workflow that runs by itself is not published to wait unasked** (OpenAgenticFramework#788).
Before a publish card, ``workflows.request_publish`` reads the draft: with an unattended trigger
(``UNATTENDED_TRIGGERS``) and a step whose call will stop for a person on every run
(``runs_that_will_wait``), it answers ``runs_will_wait`` with each step, tool and fix, and creates
no card, until it is called with ``runs_wait_accepted`` = that answer's ``accept_with`` (a
fingerprint of the revision and the waits) after the person answered; the card then
says it too. A card alone is not enough: the build's own rule approves it at creation, unseen.

**Starting and stopping a live version's triggers** (``workflows.request_triggers``,
OpenAgenticFramework#657) is the same two calls, its card bound to the published version.
"""

import ast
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
    OutcomeUnknown,
    approved_body,
    approved_by,
    as_dict,
    not_started,
    pick,
    read_the_test,
)
from .record import record_change
from .runs import NOT_REACHED, card_line, empty_output, latest_test, needs_a_test, test_refusal

__all__ = [
    "BINDING_PREFIX",
    "add_node",
    "check_expression",
    "connect_nodes",
    "describe_problems",
    "create",
    "disconnect",
    "get",
    "find_recipes",
    "recipe_query",
    "list_node_kinds",
    "lock",
    "remove_node",
    "update_node",
    "request_digest",
    "request_publish",
    "request_test_run",
    "request_triggers",
    "set_mapping",
]

_TARGET = "workflow"

#: What the assistant is told when another person is editing the workflow by hand (oaf-api#602):
#: its writes take the edit lock themselves, so only another user's live lock refuses one.
LOCKED = (
    "another person is editing this workflow by hand right now, so the change was not applied: "
    "tell the person you are helping, and try again only once they say that editor is done"
)
#: The node fields ``workflows.add_node`` passes through (M08 ``Node``), beside ``id`` and ``kind``.
NODE_FIELDS = ("settings", "mode", "position", "on_error", "always_run", "retry")
#: The longest ``q`` ``listRecipes`` takes (``oaf_kernel.workflows.recipes.MAX_QUERY_LENGTH``; this
#: module is standard library only, so it keeps its own copy, held equal by a test).
MAX_RECIPE_QUERY = 200
#: Vertical distance between nodes the tool places itself; the canvas lays the graph out again.
_ROW = 120


# ---------------------------------------------------------------- reads


async def get(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """The draft as M08 has it now, graph problems included, and a note naming each agent step
    whose agent has unpublished changes the workflow will not run."""
    workflow = _object(await ctx.call("workflows.get", path={"workflow_id": args["workflow_id"]}))
    return {"workflow": workflow, **_with_warning(None, await _agents_behind(ctx, workflow))}


async def list_node_kinds(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """The installed node-kind catalogue: each kind's ports, modes and settings schema."""
    answer = await ctx.call("node_kinds.list", query=pick(args, "group", "limit", "cursor"))
    return _object(answer)


async def find_recipes(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """Recipes for a task in plain words (OpenAgenticFramework#743): which node kinds and tools to
    combine, the steps in order, the limits and a minimal example, best first, and the index of
    every recipe. The platform's own text, answered as the API gave it.

    The task comes at any length and is shortened here to what ``listRecipes`` takes
    (``recipe_query``), so a long request is searched rather than bounced back to the person
    (OpenAgenticFramework#56)."""
    query = pick(args, "q", "limit")
    query["q"] = recipe_query(query["q"])
    answer = await ctx.call("recipes.find", query=query)
    return _object(answer)


def recipe_query(task: str) -> str:
    """``task`` with its whitespace folded, cut at the last whole word that fits
    ``MAX_RECIPE_QUERY``, or at the limit itself when the first word alone is longer."""
    folded = " ".join(task.split())
    if not folded:  # only whitespace: sent as it came, so the API answers it as before
        return task[:MAX_RECIPE_QUERY]
    if len(folded) <= MAX_RECIPE_QUERY:
        return folded
    cut = folded[: MAX_RECIPE_QUERY + 1].rsplit(" ", 1)[0]
    return cut if len(cut) <= MAX_RECIPE_QUERY else folded[:MAX_RECIPE_QUERY]


#: What a check that named no source answers beside ``ok`` (OpenAgenticFramework#628): with nothing
#: to look fields up in, M08 only parses, so ``ok: true`` says nothing about the fields.
SYNTAX_ONLY = (
    "only the syntax was checked: no field was looked up, so a field that does not exist still "
    "passes. To check the fields, call again with workflow_id and node_id (the step the "
    "expression is written for) and map only the fields the answer says exist"
)
#: What a draft-step check adds when it found nothing: M08 checks fields only for a step fed by
#: exactly one step whose kind declares its output, else it only parses (``draft_scope_shapes``),
#: and its answer does not say which. So ``ok`` there is not proof the fields exist.
DRAFT_UNSHAPED = (
    "fields are checked only when the step before this one declares its output (node_kinds.list "
    "output_shape) and it is the only step feeding this one; otherwise only the syntax was "
    "checked. For such a step, read the fields from its last test run's output before you map them"
)


#: What a call naming a draft step and a run together is told (OpenAgenticFramework#628): the live
#: model sent both after a test run, and "name one source" did not say what either one checks.
TWO_SOURCES = (
    "name one source per call. workflow_id and node_id check the expression for the draft step it "
    "is written in (node_id is that step), against the fields that reach it, node.<step> "
    "included. run_id and node_id evaluate it on one output item of that step in that run "
    "(node_id is the step whose output it reads; only item or items are filled, not node). "
    "Call once per source"
)


async def check_expression(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """``checkExpression`` always; ``previewExpression`` only for a clean expression and an item
    named by reference. ``workflow_id`` with ``node_id`` checks against that draft step's scope
    shape (M08 *Amendments (2026-11-28, OpenAgenticFramework#628)* point 2.3): what the step
    before it declares it outputs, so a guessed field is ``expression.field_missing`` naming
    the fields that exist, before any run."""
    expression = args["expression"]
    reference = pick(args, "sample_id", "run_id", "node_id", "workflow_id")
    if "run_id" in reference and "node_id" not in reference:
        raise Failure("tool.input_invalid", "a run's item is named by its run and node")
    if "workflow_id" in reference and "node_id" not in reference:
        raise Failure("tool.input_invalid", "a draft's step is named by its workflow and node")
    if "workflow_id" in reference and "run_id" in reference:
        raise Failure("tool.input_invalid", TWO_SOURCES)
    if "workflow_id" in reference and "sample_id" in reference:
        raise Failure("tool.input_invalid", "name one source: a draft's step, a run or a sample")
    if "sample_id" in reference and "run_id" in reference:
        raise Failure("tool.input_invalid", "name a sample or a run, not both")
    if reference and "scope_shape" in args:
        raise Failure("tool.input_invalid", "name an item or a scope shape, not both")
    if "run_id" in reference:
        return await _check_against_run(ctx, args, expression, reference)
    body: dict[str, Any] = {"expression": expression, **reference}
    if "scope_shape" in args:
        body["scope_shape"] = args["scope_shape"]
    checked = _object(await ctx.call("workflows.check_expression.check", body=body))
    problems = checked.get("problems")
    if not isinstance(problems, list):
        raise Failure("tool.output_invalid", "the API answered no problem list")
    result: dict[str, Any] = {"ok": not problems, "problems": problems}
    if isinstance(checked.get("type"), str):
        result["type"] = checked["type"]
    if not reference and "scope_shape" not in args:
        result["note"] = SYNTAX_ONLY
    elif "workflow_id" in reference and not problems:
        result["note"] = DRAFT_UNSHAPED
    if problems or not ({"sample_id", "run_id"} & set(reference)):
        return result
    preview_body = _preview_body(args, expression, reference)
    preview = _object(await ctx.call("workflows.check_expression", body=preview_body))
    result["preview"] = pick(preview, "value", "type")
    return result


def _preview_body(
    args: dict[str, Any], expression: str, reference: dict[str, Any]
) -> dict[str, Any]:
    """``previewExpression``'s body. M08 requires ``item_index`` for ``scope: item`` (its
    default) and refuses it for ``scope: items``: the first item is meant when none is named, and
    an index beside ``scope: items`` is left out."""
    body: dict[str, Any] = {
        "expression": expression,
        **reference,
        **pick(args, "item_index", "scope"),
    }
    if body.get("scope", "item") == "item":
        body.setdefault("item_index", 0)
    else:
        body.pop("item_index", None)
    return body


async def _check_against_run(
    ctx: Ctx, args: dict[str, Any], expression: str, reference: dict[str, Any]
) -> dict[str, Any]:
    """A run's node, by preview only (OpenAgenticFramework#628). ``checkExpression`` by run reads
    the run's items through M9, which admits the assistant's run only while ``previewExpression``
    is served, so for this caller it answers ``run.not_found`` for every run, its own included.
    The expression is parsed with no source (which reads nothing), and a clean one is previewed
    on the run's item: the first one unless ``item_index`` names another, or every item for
    ``scope: items``. A preview refused with the expression's own problem (a 400 whose details
    carry it) is that problem in the answer, never a failed call."""
    checked = _object(
        await ctx.call("workflows.check_expression.check", body={"expression": expression})
    )
    problems = checked.get("problems")
    if not isinstance(problems, list):
        raise Failure("tool.output_invalid", "the API answered no problem list")
    if problems:
        return {"ok": False, "problems": problems}
    preview_body = _preview_body(args, expression, reference)
    try:
        preview = _object(await ctx.call("workflows.check_expression", body=preview_body))
    except Failure as refused:
        problem = refused.details.get("problem")
        if isinstance(problem, dict) and refused.code.startswith("expression."):
            return {"ok": False, "problems": [problem]}
        raise
    result: dict[str, Any] = {"ok": True, "problems": [], "preview": pick(preview, "value", "type")}
    if isinstance(preview.get("type"), str):
        result["type"] = preview["type"]
    return result


#: A name in a graph problem: a node id, a setting path, a field, an error code. Anything else
#: (a sentence, a newline) is left out of the text the model reads.
_NAME = re.compile(r"[A-Za-z0-9_.:@/$-]{1,80}")
_PROBLEM_LINES = 10
_AVAILABLE_SHOWN = 50


def _name(value: Any) -> str | None:
    # fullmatch, never match with ``$``: ``$`` also matches before a final newline.
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def describe_problems(problems: Any) -> str:
    """M08's graph problems (``Workflow.problems``, or a refusal's ``details.problems``) as one
    line the model can act on (OpenAgenticFramework#628): each step, the setting, and for a field
    that does not exist the fields that do. Built from names only, at most ten problems."""
    lines: list[str] = []
    items = [p for p in problems if isinstance(p, dict)] if isinstance(problems, list) else []
    for problem in items[:_PROBLEM_LINES]:
        # The problem's own fields win over anything of the same name in its params.
        params = {**as_dict(problem.get("params")), **problem}
        node = _name(params.get("node_id"))
        setting = _name(params.get("setting"))
        edge = params.get("edge_index")
        on_edge = f"the connection into it (edge {edge})" if isinstance(edge, int) else None
        where = (
            ", ".join(x for x in (f"step {node}" if node else None, on_edge, setting) if x)
            or "graph"
        )
        code = _name(params.get("code")) or _name(params.get("reason")) or "problem"
        field = _name(params.get("field"))
        available = params.get("available")
        if code == "expression.field_missing" and field and isinstance(available, list):
            names = [n for n in (_name(a) for a in available[:_AVAILABLE_SHOWN]) if n]
            has = f"; it has: {', '.join(names)}" if names else ""
            lines.append(f'{where}: field "{field}" does not exist there{has}')
        else:
            reason = _name(params.get("reason"))
            detail = f" ({reason})" if reason and reason != code else ""
            lines.append(f"{where}: {code}{detail}")
    if len(items) > _PROBLEM_LINES:
        lines.append(f"and {len(items) - _PROBLEM_LINES} more")
    # Never an empty list after a colon: the model is told to read the draft instead.
    return "; ".join(lines) or "read them with workflows.get"


#: A test or publish request for a draft M08 would refuse to freeze (its ``problems``, publish
#: steps 3 and 4, which ``freeze_draft_for_test`` applies too): no card, and the list.
_DRAFT_HAS_PROBLEMS = (
    "no card was created: the draft has problems, and the platform neither tests nor publishes a "
    "draft with problems: {problems}. Fix each one, mapping only the fields listed, check the "
    "expressions with workflows.check_expression (workflow_id and node_id), then ask again"
)
_TEST_NOT_STARTED = (
    "the test did not start: the draft has problems: {problems}. Fix each one, mapping only the "
    "fields listed, then ask again with workflows.request_test_run without action_id"
)


# ---------------------------------------------------------------- writes


#: What the assistant is told when a publish request finds a draft with no passing latest test.
_TEST_GATE = {
    "last_test_failed": (
        "no card was created: the latest test of this draft failed (run {run_id}), and the "
        "platform publishes a workflow only after a passing test of what is published. Read that "
        "run, fix the draft from the fields its items really have, test again with "
        "workflows.request_test_run, and ask to publish only after a test passes. Do not ask the "
        "person to publish anyway; they can do that themselves from the workflow's page"
    ),
    "no_passing_test": (
        "no card was created: this draft has no passing test yet, and the platform publishes a "
        "workflow only after a passing test of what is published. Test it with "
        "workflows.request_test_run, fix what fails, and ask to publish only after a test passes"
    ),
}


def _test_gate(workflow: dict[str, Any]) -> str | None:
    """Why M08 would refuse to publish this draft (``Workflow.last_test``), or ``None``. A platform
    that sends no ``last_test`` (before OpenAgenticFramework#628) is never refused here."""
    if "last_test" not in workflow:
        return None
    last = workflow["last_test"]
    if last is None:
        return _TEST_GATE["no_passing_test"]
    if isinstance(last, dict) and last.get("outcome") == "passed":
        return None
    run_id = last.get("run_id") if isinstance(last, dict) else None
    return _TEST_GATE["last_test_failed"].format(run_id=run_id or "unknown")


#: A second create in a workflow-build conversation (OpenAgenticFramework#628).
_BUILD_TARGET_EXISTS = (
    "no workflow was created: this conversation already created workflow {workflow_id}, and a "
    "build conversation builds one workflow. Continue that one: read it with workflows.get and "
    "keep editing it. Do not call workflows.create again"
)


async def create(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """``createWorkflow``: a new empty draft, whose lock the caller holds (M08), then its record.
    A second create in a workflow build is refused (``workflow.build_target_exists``) with the
    workflow to continue (OpenAgenticFramework#628)."""
    try:
        answer = await ctx.call("workflows.create", body=pick(args, "name", "description"))
    except Failure as failure:
        if failure.code != "workflow.build_target_exists":
            raise
        existing = failure.details.get("workflow_id")
        raise Failure(
            "workflow.build_target_exists",
            _BUILD_TARGET_EXISTS.format(workflow_id=existing or "(see workflows.get)"),
            details={"workflow_id": existing} if existing else None,
        ) from None
    workflow = _object(answer)
    workflow_id, revision = _identity(workflow)
    change = await record_change(
        ctx,
        answer,
        operation_id="createWorkflow",
        target_kind=_TARGET,
        target_id=workflow_id,
        revision_after=revision,
    )
    return {"workflow": workflow, "changed": True, "change": change}


#: The web tools that reach a site only by its address. The ``http.*`` ones do too when given a
#: ``url``; given a ``path`` they use the step's connection.
_ADDRESS_ONLY_TOOLS = frozenset({"rss.read", "web.fetch"})
_STEP_REACHES_NO_SITE = (
    "a tool.call step cannot reach a site by its address, so {tool} would fail in every run: the "
    "step was not saved. "
)
_READ_WITH_AN_AGENT = (
    "To read a feed or page, make an agent with rss.read or web.fetch and the site's host in its "
    "allowed_hosts, publish it, and use an agent.published step. To start the workflow from a "
    "feed's new entries, use trigger.watcher"
)
_HTTP_TAKES_A_PATH = (
    "To call an API or send something, give the step a connection_id and a path instead of a url. "
)
_WEBHOOK_TAKES_A_PATH = (
    "an output.webhook step takes no url: it posts to a path under an HTTP connection, so the step "
    "was not saved. Give it that connection's connection_id and a path from /. If the address "
    "takes no key, see the recipe post-from-an-unattended-workflow"
)


def _reaches_no_site(node: dict[str, Any]) -> None:
    """Refuses a ``tool.call`` or ``output.webhook`` step that can never send (oaf-box#38): its box
    holds only the routes of the step's own connection, never one to a site by its address. Only
    the step being written is read, so a draft that already has one can still be changed."""
    slug = as_dict(node.get("kind")).get("slug")
    settings = as_dict(node.get("settings"))
    if slug == "output.webhook" and "url" in settings:
        raise Failure("tool.input_invalid", _WEBHOOK_TAKES_A_PATH)
    if slug != "tool.call":
        return
    tool = as_dict(settings.get("tool")).get("tool_id")
    by_url = "url" in as_dict(as_dict(settings.get("args")).get("fields"))
    if not isinstance(tool, str) or tool not in _WEB_TOOLS:
        return
    if tool in _ADDRESS_ONLY_TOOLS:
        fix = _READ_WITH_AN_AGENT
    elif by_url:
        fix = _HTTP_TAKES_A_PATH + _READ_WITH_AN_AGENT
    else:
        return
    raise Failure("tool.input_invalid", _STEP_REACHES_NO_SITE.format(tool=tool) + fix)


async def add_node(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    node: dict[str, Any] = {"id": args["node_id"], "kind": args["kind"]}
    node.update(pick(args, *NODE_FIELDS))
    node.setdefault("settings", {})
    _reaches_no_site(node)

    def graph(current: dict[str, Any]) -> dict[str, Any] | None:
        nodes, edges = _nodes(current), _edges(current)
        if any(n["id"] == node["id"] for n in nodes):
            raise Failure("tool.input_invalid", "the workflow already has a node with that id")
        placed = dict(node)
        placed.setdefault("position", {"x": 0, "y": _ROW * len(nodes)})
        return {"nodes": [*nodes, placed], "edges": edges}

    return await _change_graph(ctx, "workflows.add_node", args["workflow_id"], graph)


async def update_node(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """Changes one node in place, keeping its connections and their mappings. Only the fields
    given are changed, and ``settings`` replaces the node's settings rather than merging into
    them. The kind cannot change: a step of another kind is a different step, so remove it and
    add the new one. Nothing is written when the fields given already hold those values."""
    node_id = args["node_id"]
    changes = pick(args, *NODE_FIELDS)

    def graph(current: dict[str, Any]) -> dict[str, Any] | None:
        nodes, edges = _nodes(current), _edges(current)
        found = next((n for n in nodes if n["id"] == node_id), None)
        if found is None:
            raise Failure("tool.input_invalid", "the workflow has no node with that id")
        changed = {**found, **changes}
        if changed == found:
            return None
        _reaches_no_site(changed)
        return {"nodes": [changed if n["id"] == node_id else n for n in nodes], "edges": edges}

    return await _change_graph(ctx, "workflows.update_node", args["workflow_id"], graph)


async def remove_node(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """Removes the node and every edge into or out of it."""
    node_id = args["node_id"]

    def graph(current: dict[str, Any]) -> dict[str, Any] | None:
        nodes, edges = _nodes(current), _edges(current)
        kept = [n for n in nodes if n["id"] != node_id]
        if len(kept) == len(nodes):
            return None
        linked = [e for e in edges if node_id not in (e["from_node"], e["to_node"])]
        return {"nodes": kept, "edges": linked}

    return await _change_graph(ctx, "workflows.remove_node", args["workflow_id"], graph)


async def connect_nodes(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    edge: dict[str, Any] = {
        "from_node": args["from_node"],
        "from_port": args.get("from_port", "main"),
        "to_node": args["to_node"],
        "to_port": args.get("to_port", "main"),
    }
    if "mapping" in args:
        _no_assignment(args["mapping"])
        edge["mapping"] = {"fields": args["mapping"]}
        await _check_input_field(ctx, args["workflow_id"], edge["to_node"], args["mapping"])

    def graph(current: dict[str, Any]) -> dict[str, Any] | None:
        nodes, edges = _nodes(current), _edges(current)
        ids = {n["id"] for n in nodes}
        if edge["from_node"] not in ids or edge["to_node"] not in ids:
            raise Failure("tool.input_invalid", "both nodes must be in the workflow")
        if "mapping" in args:
            _agent_fields(nodes, edge["to_node"], args["mapping"], edge["from_node"])
        if any(_key(e) == _key(edge) for e in edges):
            return None  # already connected: set_mapping changes a mapping
        return {"nodes": nodes, "edges": [*edges, edge]}

    return await _change_graph(ctx, "workflows.connect_nodes", args["workflow_id"], graph)


async def disconnect(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """Removes the edges from one node to another, only those on the given ports when named."""

    def matches(e: dict[str, Any]) -> bool:
        return bool(
            e["from_node"] == args["from_node"]
            and e["to_node"] == args["to_node"]
            and e["from_port"] == args.get("from_port", e["from_port"])
            and e["to_port"] == args.get("to_port", e["to_port"])
        )

    def graph(current: dict[str, Any]) -> dict[str, Any] | None:
        nodes, edges = _nodes(current), _edges(current)
        kept = [e for e in edges if not matches(e)]
        return {"nodes": nodes, "edges": kept} if len(kept) != len(edges) else None

    return await _change_graph(ctx, "workflows.disconnect", args["workflow_id"], graph)


#: The agent step kinds: their message comes from the mapping on the edge into them
#: (``task``, or ``input`` for an agent with input fields); ``thread_key`` is their one
#: expression setting.
_AGENT_KINDS = frozenset({"agent.published", "agent.quick"})

#: The accepted shape, said in every refusal that is about it.
AGENT_MESSAGE_SHAPE = (
    "Into an agent step, call workflows.set_mapping with edge {from_node, to_node} and value "
    '{"task": "item.title"}; for an agent with input fields, value '
    '{"input": "{\\"title\\": item.title}"}, the map literal as one string.'
)

#: ``task = item.title``: an assignment written where only the expression goes.
_ASSIGNMENT = re.compile(r"\s*[A-Za-z_][A-Za-z0-9_.]*\s*=(?!=)")


def _no_assignment(fields: dict[str, Any]) -> None:
    """Refuses a mapping value written as ``field = expression``: the key is the field. A text
    with ``{{ }}`` holes is text and may hold an ``=``."""
    if any(isinstance(v, str) and "{{" not in v and _ASSIGNMENT.match(v) for v in fields.values()):
        raise Failure(
            "tool.input_invalid",
            "a mapping value is the expression only, never field = expression. "
            + AGENT_MESSAGE_SHAPE,
        )


#: The fields an agent step reads from the mapping on the connection into it, by kind: the
#: message ``task`` with its ``fields``, and for a published agent its structured ``input``.
#: The run ignores any other field, and an edge with neither ``task`` nor ``input`` gives the
#: step no message (graph rule ``agent_task_missing``, run-time ``step.agent_message_missing``).
_AGENT_FIELDS = {
    "agent.published": frozenset({"task", "fields", "input"}),
    "agent.quick": frozenset({"task", "fields"}),
}
_AGENT_MESSAGE = {
    "agent.published": frozenset({"task", "input"}),
    "agent.quick": frozenset({"task"}),
}

#: The accepted shape for an inline agent, which has no input fields.
_QUICK_MESSAGE_SHAPE = 'Into an agent step, map its message into task, e.g. {"task": "item.title"}.'


#: A mapping that reads a field the step before never outputs (an RSS workflow build, 8 Dec 2026:
#: the sources step returned only ``url`` and the agent step was given ``item.title``, as if the
#: address were the feed; three tests failed the same way).
_FIELD_NOT_OUTPUT = (
    "step {source} outputs items with only {has}, so item.{field} does not exist there. A web "
    'address is not its content: map {{"task": "item.url"}} and let the agent read it with '
    "rss.read or web.fetch"
)
_ITEM_FIELD = re.compile(r"\bitem\.([A-Za-z_][A-Za-z0-9_]*)")


def _literal_fields(node: dict[str, Any] | None) -> set[str] | None:
    """The keys of the items a ``data.code`` step returns when its ``run`` returns one literal
    list of dicts with text keys, read without running it; ``None`` for any other step."""
    if node is None or as_dict(node.get("kind")).get("slug") != "data.code":
        return None
    source = as_dict(node.get("settings")).get("source")
    try:
        tree = ast.parse(source) if isinstance(source, str) else None
    except SyntaxError:
        return None
    returns = [n.value for n in ast.walk(tree) if isinstance(n, ast.Return)] if tree else []
    if len(returns) != 1 or not isinstance(returns[0], ast.List) or not returns[0].elts:
        return None
    keys: set[str] = set()
    for element in returns[0].elts:
        if not isinstance(element, ast.Dict):
            return None
        for key in element.keys:
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                return None
            keys.add(key.value)
    return keys


def _agent_fields(
    nodes: list[dict[str, Any]], to_node: Any, fields: dict[str, Any], from_node: Any = None
) -> None:
    """Refuses a mapping into an agent step that names no message field, or a field the run
    ignores there, or an ``item`` field the step before plainly never outputs. Every other node
    kind takes any fields."""
    target = [n for n in nodes if n["id"] == to_node]
    slug = as_dict(target[0].get("kind")).get("slug") if target else None
    if slug not in _AGENT_FIELDS:
        return
    shape = AGENT_MESSAGE_SHAPE if slug == "agent.published" else _QUICK_MESSAGE_SHAPE
    ignored = sorted(set(fields) - _AGENT_FIELDS[slug])
    if ignored:
        raise Failure(
            "tool.input_invalid",
            f"an agent step never reads {', '.join(ignored)} from the connection into it. " + shape,
        )
    if not _AGENT_MESSAGE[slug] & set(fields):
        raise Failure(
            "tool.input_invalid",
            "the connection into an agent step must map its message. " + shape,
        )
    has = _literal_fields(next((n for n in nodes if n["id"] == from_node), None))
    if has is None:
        return
    for value in fields.values():
        for field in _ITEM_FIELD.findall(value) if isinstance(value, str) else []:
            if field not in has:
                raise Failure(
                    "tool.input_invalid",
                    _FIELD_NOT_OUTPUT.format(
                        source=from_node, has=", ".join(sorted(has)), field=field
                    ),
                )


#: An ``input`` mapping into a step whose agent declares no input fields (an RSS workflow build,
#: 8 Dec 2026: the example's ``{"input": "{\"title\": item.title, ...}"}`` copied as it is). The
#: step then never gets its message, and the test failed on fields the items did not have.
_NO_INPUT_FIELDS = (
    'the agent "{name}" declares no input fields (input_schema), so its step reads only task: map '
    'the message into task from a field the step before outputs, e.g. {{"task": "item.url"}}'
)


async def _check_input_field(
    ctx: Ctx, workflow_id: str, to_node: Any, fields: dict[str, Any]
) -> None:
    """Refuses an ``input`` mapping into an ``agent.published`` step whose agent has no input
    schema with properties. An agent or a workflow that cannot be read is left to the server."""
    if "input" not in fields:
        return
    try:
        workflow = _object(await ctx.call("workflows.get", path={"workflow_id": workflow_id}))
        node = next((n for n in _nodes(_graph(workflow)) if n.get("id") == to_node), None)
        if node is None or as_dict(node.get("kind")).get("slug") != "agent.published":
            return
        agent_id = _str(as_dict(node.get("settings")).get("agent_id"))
        if agent_id is None:
            return
        agent = _object(await ctx.call("agents.get", path={"agent_id": agent_id}))
    except Failure:
        return
    if not as_dict(as_dict(agent.get("input_schema")).get("properties")):
        name = _str(agent.get("name")) or agent_id
        raise Failure("tool.input_invalid", _NO_INPUT_FIELDS.format(name=name))


async def set_mapping(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """Sets where expressions sit: an edge's mapping (``edge``), or one setting of a node
    (``node_id`` and ``setting``, ``fields`` by default): an object is stored as a mapping
    (``{"fields": value}``), a text (a condition, a holed text) or a list as given."""
    has_edge, has_node = "edge" in args, "node_id" in args
    if has_edge == has_node:
        raise Failure("tool.input_invalid", "name an edge or a node, exactly one")
    value = args["value"]
    if has_edge and isinstance(value, dict):
        await _check_input_field(
            ctx, args["workflow_id"], as_dict(args["edge"]).get("to_node"), value
        )

    def graph(current: dict[str, Any]) -> dict[str, Any] | None:
        nodes, edges = _nodes(current), _edges(current)
        if has_edge:
            if not isinstance(value, dict):
                raise Failure(
                    "tool.input_invalid",
                    "an edge's mapping is an object of fields. " + AGENT_MESSAGE_SHAPE,
                )
            _no_assignment(value)
            wanted = as_dict(args["edge"])
            key = (
                wanted.get("from_node"),
                wanted.get("from_port", "main"),
                wanted.get("to_node"),
                wanted.get("to_port", "main"),
            )
            found = [e for e in edges if _key(e) == key]
            if not found:
                raise Failure("tool.input_invalid", "the workflow has no such edge")
            if value:  # an empty mapping clears the edge's: its items pass unchanged
                _agent_fields(nodes, key[2], value, key[0])
            mapping = {"fields": value} if value else None
            if found[0].get("mapping") == mapping:
                return None
            found[0]["mapping"] = mapping
            return {"nodes": nodes, "edges": edges}
        target = [n for n in nodes if n["id"] == args["node_id"]]
        if not target:
            raise Failure("tool.input_invalid", "the workflow has no such node")
        settings = as_dict(target[0].get("settings"))
        setting = args.get("setting", "fields")
        slug = as_dict(target[0].get("kind")).get("slug")
        if slug in _AGENT_KINDS and setting != "thread_key":
            raise Failure(
                "tool.input_invalid",
                "an agent step takes its message on the connection into it, not as a setting. "
                + AGENT_MESSAGE_SHAPE,
            )
        # An object is a mapping and is stored as M08's ``Mapping`` (``{"fields": ...}``), the
        # shape of a mapping slot in every kind's settings schema; text and lists as they are.
        stored = {"fields": value} if isinstance(value, dict) else value
        if slug == "output.webhook" and setting in ("connection_id", "path"):
            # A step saved when it took a ``url`` is repaired by giving it these two: no tool
            # removes a setting, and with the ``url`` left it could never be published.
            settings = {k: v for k, v in settings.items() if k != "url"}
        if settings == {**as_dict(target[0].get("settings")), setting: stored}:
            return None
        target[0]["settings"] = {**settings, setting: stored}
        _reaches_no_site(target[0])
        return {"nodes": nodes, "edges": edges}

    return await _change_graph(ctx, "workflows.set_mapping", args["workflow_id"], graph)


async def lock(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """``acquire`` (``workflows.lock``), ``renew`` (``workflows.lock.renew``) or ``release``
    (``workflows.lock.release``) the draft's edit lock: one call."""
    step = {"acquire": "workflows.lock", "renew": "workflows.lock.renew"}.get(
        args["action"], "workflows.lock.release"
    )
    answer = await ctx.call(step, path={"workflow_id": args["workflow_id"]})
    if step == "workflows.lock.release":
        return {"held": False}
    return {"held": True, "lock": _object(answer)}


async def _change_graph(
    ctx: Ctx,
    step: str,
    workflow_id: str,
    graph_for: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any]:
    """Re-read, send the whole changed graph with ``If-Match``, re-read and send once more on
    ``workflow.stale_draft``, then record the change."""
    for attempt in (1, 2):
        workflow = _object(await ctx.call("workflows.get", path={"workflow_id": workflow_id}))
        _, revision = _identity(workflow)
        graph = graph_for(_graph(workflow))
        if graph is None:
            return {"workflow": workflow, "changed": False}
        try:
            answer = await ctx.call(
                step, path={"workflow_id": workflow_id}, body={"graph": graph}, if_match=revision
            )
        except Failure as failure:
            if failure.code == "workflow.stale_draft" and attempt == 1:
                continue
            if failure.code == "workflow.locked":
                raise Failure("workflow.locked", LOCKED) from failure
            raise
        changed = _object(answer)
        _, revision_after = _identity(changed)
        change = await record_change(
            ctx,
            answer,
            operation_id="updateWorkflowDraft",
            target_kind=_TARGET,
            target_id=workflow_id,
            revision_after=revision_after,
        )
        return {"workflow": changed, "changed": True, "change": change}
    raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises


# ---------------------------------------------------------------- requests for a person


#: The line of a test run's pending action that binds its input.
BINDING_PREFIX = "Request digest: sha256:"
_BINDING = re.compile(r"^Request digest: sha256:([0-9a-f]{64})$", re.MULTILINE)
_SHOWN_INPUT_CHARS = 1500


def request_digest(body: dict[str, Any]) -> str:
    """SHA-256 of what a test run's approval binds, as canonical JSON: ``{"input": ...}`` for a
    given input, and ``{"input_source": "trigger"}`` for a test with the trigger's own sample
    (M08 *Amendments (2026-11-28, OpenAgenticFramework#612)* point 3)."""
    bound: dict[str, Any] = (
        {"input_source": "trigger"}
        if body.get("input_source") == "trigger"
        else {"input": body.get("input")}
    )
    canonical = json.dumps(bound, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: What the card says for a test with the trigger's sample: the person approves the source, never a
#: particular item (OpenAgenticFramework#612).
TRIGGER_SAMPLE_SHOWN = "the newest item from the trigger, fetched when the test starts"


async def request_test_run(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """With ``input``, a test of that input. Without it (OpenAgenticFramework#612), a test with
    the trigger's real sample: M08 fetches the feed's newest item or takes the schedule's slot when
    the test starts, and the approval binds that source rather than an item."""
    body: dict[str, Any] = (
        {"input": args["input"]} if "input" in args else {"input_source": "trigger"}
    )
    try:
        return await _request(
            ctx,
            "workflows.request_test_run",
            "startWorkflowTestRun",
            args,
            subject="Run a test of this workflow",
            confirmed_body=body,
            if_match=False,
            binding=request_digest(body),
        )
    except Failure as failure:
        if failure.code == "workflow.trigger_sample_failed":
            reason = failure.details.get("reason")
            raise Failure(
                failure.code,
                "no sample could be fetched from the trigger"
                + (f" (reason: {reason})" if isinstance(reason, str) else "")
                + ": tell the person why in plain words and ask for a sample input if they want "
                "to test anyway",
            ) from failure
        if failure.code == "workflow.test_input_required":
            raise Failure(
                failure.code,
                "this workflow's trigger gives no sample of its own: ask the person for a sample "
                "input and call again with it",
            ) from failure
        raise


#: The triggers that start runs with nobody there (OpenAgenticFramework#788). A manual or form
#: start has a person at it; a schedule, a feed, a caller or an email does not.
UNATTENDED_TRIGGERS = frozenset(
    {"trigger.schedule", "trigger.watcher", "trigger.webhook", "trigger.email"}
)
#: The steps whose own settings carry the approval pair (M08 catalogue: ``tool.call`` and
#: ``output.webhook``) or whose tool is called with none (``output.message`` declares no pair, so
#: it always asks).
_TOOL_STEPS = frozenset({"tool.call", "output.webhook", "output.message"})
#: The tool of a kind whose tool the platform chooses (``oaf_kernel.workflows.node_kinds.
#: FIXED_TOOLS``; this package may not import the kernel, so a test holds the two together).
_FIXED_TOOLS = {"output.webhook": "http.request"}

_RUNS_WILL_WAIT = (
    "No publish card was created. This workflow runs by itself ({triggers}), so nobody is there "
    "when it runs, and every run it starts has read outside content: each step below will stop "
    "and wait for a person to approve it, on every run. Tell the person that plainly now, before "
    "anything is published, name each step and tool, and ask them to choose. Either they make the "
    "calls run on their own (each item's fix says how; you cannot do it for an agent's tool, only "
    "a person can), and you ask to publish once they say it is done; or they want it published "
    "anyway, knowing every run waits for them, and only then you call this tool again with "
    "runs_wait_accepted set to this answer's accept_with."
)
_AGENT_FIX = (
    'open the agent "{agent}", and on its AI & Tools tab, under Tools, for {tool}, turn off "Ask '
    'before running" and turn on "Safe after untrusted input", then publish the agent'
)
_UNPUBLISHED_FIX = (
    'the agent "{agent}" has changes that are not published, and this workflow runs its published '
    "version: publish the agent, then ask again"
)
_STEP_FIX = (
    "set approval_off and safe_after_untrusted to true on step {step} (tell the person you will, "
    "and why)"
)
_MESSAGE_FIX = (
    "an output.message step always asks; to send without asking, use a tool.call step with the "
    "same tool and approval_off and safe_after_untrusted true"
)
_UNREADABLE = "it could not be read whether {tool} changes something, so it is taken to wait"


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


async def _changes_something(ctx: Ctx, tool_id: str, cache: dict[str, bool | None]) -> bool | None:
    """Whether M05 describes ``tool_id`` as ``write_act`` (True) or ``read`` (False); ``None``
    when it could not be read, which the caller takes as "it waits", never as "it does not"."""
    if tool_id not in cache:
        try:
            described = _object(await ctx.call("tools.describe", path={"tool_id": tool_id}))
        except Failure:
            cache[tool_id] = None
        else:
            effect = described.get("effect")
            cache[tool_id] = (
                {"read": False, "write_act": True}.get(effect) if isinstance(effect, str) else None
            )
    return cache[tool_id]


def _wait(step: str, tool: str | None, fix: str, agent_id: str | None = None) -> dict[str, str]:
    wait = {"step": step}
    if tool is not None:
        wait["tool"] = tool
    if agent_id is not None:
        wait["agent_id"] = agent_id
    wait["fix"] = fix
    return wait


async def runs_that_will_wait(
    ctx: Ctx, workflow: dict[str, Any], agents: dict[str, dict[str, Any] | None] | None = None
) -> tuple[list[str], list[dict[str, str]], list[str]]:
    """The draft's unattended triggers, each step call that will wait for a person on every run
    they start, and the card's line for each (OpenAgenticFramework#788). No unattended trigger:
    nothing waits unasked, so nothing is read.

    A call waits unless it is a ``read`` or both ``approval_off`` and ``safe_after_untrusted``
    are on for it: a triggered start is outside content (M09 rule 7), and every run it starts --
    an agent step's, a child agent's, a sub-workflow's -- inherits it, so ``approval_off`` alone
    still waits (``oaf_kernel.approval``). An agent step is read through ``agents.get``, and so is
    each agent it uses (``child_agents``); a ``logic.subworkflow`` step's workflow through
    ``workflows.get``. The workflow runs each agent's **published** version, so an agent with
    unpublished changes is taken to wait (its draft is not what runs). Whatever cannot be read --
    a tool's effect, a sub-workflow, a chain deeper than ``_MAX_DEPTH`` -- is taken to wait.
    ``agents`` holds agents this request already read (``None``: refused), so none is read twice."""
    nodes = _nodes(_graph(workflow))
    triggers = sorted(
        {s for s in (as_dict(n.get("kind")).get("slug") for n in nodes) if s in UNATTENDED_TRIGGERS}
    )
    if not triggers:
        return [], [], []
    found = _Waits(ctx, agents)
    seen = {_str(workflow.get("id")) or ""}
    await found.steps(nodes, prefix="", depth=0, seen_workflows=seen)
    return triggers, found.waits, found.lines


#: How deep a chain of child agents or sub-workflows is read before the rest is taken to wait.
_MAX_DEPTH = 4
_TOO_DEEP = "it calls agents or workflows deeper than can be read here, so it is taken to wait"
_SUB_UNREADABLE = "its workflow {workflow} could not be read, so it is taken to wait"
_AGENT_UNREADABLE = "the agent {agent} could not be read, so it is taken to wait"
_LIST_UNREADABLE = (
    'the {what} of agent "{agent}" could not be read, so whether it waits cannot be told; it is '
    "taken to wait"
)
_SUB_UNPUBLISHED = (
    'the workflow "{name}" it calls has changes that are not published, and this step runs its '
    "published version: publish that workflow, then ask again"
)


#: One call an agent will wait on: its tool (``None`` when the agent as a whole is the reason),
#: the fix, what the card says after the step, and the agent it belongs to.
_Finding = tuple[str | None, str, str, str]


class _Waits:
    """The calls that will wait, gathered over steps, child agents and sub-workflows.

    Each agent is read once (``_agent_cache``) and its findings are reported for **every** step
    that calls it, so two steps calling one agent both reach the answer and the card."""

    def __init__(self, ctx: Ctx, docs: dict[str, dict[str, Any] | None] | None = None) -> None:
        self.ctx = ctx
        self.effects: dict[str, bool | None] = {}
        #: Each agent's findings as a step's own agent (the root of its walk). A result computed
        #: below another agent is never kept: a cycle back to an ancestor was skipped there, so it
        #: lacks what that ancestor lists, and reused as another step's root it would hide it.
        self._agent_cache: dict[str, list[_Finding]] = {}
        #: Each agent as ``agents.get`` answered it (``None``: refused), read once per check.
        self._docs: dict[str, dict[str, Any] | None] = {} if docs is None else docs
        self.waits: list[dict[str, str]] = []
        self.lines: list[str] = []

    def add(self, step: str, tool: str | None, fix: str, line: str, agent: str | None) -> None:
        self.waits.append(_wait(step, tool, fix, agent))
        self.lines.append(line)

    async def steps(
        self, nodes: list[dict[str, Any]], *, prefix: str, depth: int, seen_workflows: set[str]
    ) -> None:
        for node in nodes:
            slug = as_dict(node.get("kind")).get("slug")
            step = prefix + (_str(node.get("id")) or "?")
            settings = as_dict(node.get("settings"))
            if slug == "agent.published":
                agent_id = _str(settings.get("agent_id"))
                if agent_id is None:
                    continue  # a settings problem the draft already names
                for tool, fix, said, owner in await self.agent(agent_id, depth=depth, chain=()):
                    self.add(step, tool, fix, f"step {step} ({said})", owner)
            elif slug == "logic.subworkflow":
                await self.subworkflow(step, settings, depth=depth, seen=seen_workflows)
            elif slug in _TOOL_STEPS:
                await self.tool_step(step, slug, settings)

    async def agent(self, agent_id: str, *, depth: int, chain: tuple[str, ...]) -> list[_Finding]:
        """What ``agent_id`` and the agents it uses will wait on. ``chain`` is the path of agents
        that led here: an agent already on it is a cycle, whose calls its first visit lists."""
        if not chain and agent_id in self._agent_cache:
            return self._agent_cache[agent_id]
        found = await self._inspect(agent_id, depth=depth, chain=chain)
        if not chain:
            self._agent_cache[agent_id] = found
        return found

    async def _read_agent(self, agent_id: str) -> dict[str, Any] | None:
        if agent_id not in self._docs:
            try:
                self._docs[agent_id] = _object(
                    await self.ctx.call("agents.get", path={"agent_id": agent_id})
                )
            except Failure:
                self._docs[agent_id] = None
        return self._docs[agent_id]

    async def _inspect(
        self, agent_id: str, *, depth: int, chain: tuple[str, ...]
    ) -> list[_Finding]:
        if depth > _MAX_DEPTH:
            return [(None, _TOO_DEEP, f"agent {agent_id}, not read", agent_id)]
        agent = await self._read_agent(agent_id)
        if agent is None:
            unreadable: list[_Finding] = [
                (
                    None,
                    _AGENT_UNREADABLE.format(agent=agent_id),
                    f"agent {agent_id}, not read",
                    agent_id,
                )
            ]
            return unreadable
        name = _str(agent.get("name")) or agent_id
        whose = f'agent "{name}"'
        if agent.get("unpublished_changes") is True:
            unpublished: list[_Finding] = [
                (
                    None,
                    _UNPUBLISHED_FIX.format(agent=name),
                    f"{whose} has unpublished changes",
                    agent_id,
                )
            ]
            return unpublished
        found: list[_Finding] = []
        tools = agent.get("tools")
        if not isinstance(tools, list):
            found.append(
                (
                    None,
                    _LIST_UNREADABLE.format(what="tools", agent=name),
                    f"{whose}, tools not read",
                    agent_id,
                )
            )
            tools = []
        for entry in tools:
            tool = as_dict(entry)
            tool_id = _str(tool.get("tool_id"))
            if tool_id is None:
                found.append(
                    (
                        None,
                        _LIST_UNREADABLE.format(what="tools", agent=name),
                        f"{whose}, a tool not read",
                        agent_id,
                    )
                )
                continue
            changes = await _changes_something(self.ctx, tool_id, self.effects)
            if changes is False:
                continue
            fix = _AGENT_FIX.format(agent=name, tool=tool_id)
            if changes is None:
                # M9 fails closed on a tool M05 cannot describe: it waits whatever its settings.
                fix = f"{_UNREADABLE.format(tool=tool_id)}; {fix}, and if it still waits, remove it"
            elif tool.get("approval_off") is True and tool.get("safe_after_untrusted") is True:
                continue
            found.append((tool_id, fix, f"{tool_id} of {whose}", agent_id))
        children = agent.get("child_agents")
        if not isinstance(children, list):
            found.append(
                (
                    None,
                    _LIST_UNREADABLE.format(what="child agents", agent=name),
                    f"{whose}, child agents not read",
                    agent_id,
                )
            )
            children = []
        for child in children:
            child_id = _str(child)
            if child_id is None:
                found.append(
                    (
                        None,
                        _LIST_UNREADABLE.format(what="child agents", agent=name),
                        f"{whose}, a child agent not read",
                        agent_id,
                    )
                )
                continue
            if child_id == agent_id or child_id in chain:
                continue  # a cycle: the agent's first visit on this path lists its calls
            for child_tool, child_fix, said, owner in await self.agent(
                child_id, depth=depth + 1, chain=(*chain, agent_id)
            ):
                found.append((child_tool, child_fix, f"{said} via {whose}", owner))
        return found

    async def subworkflow(
        self, step: str, settings: dict[str, Any], *, depth: int, seen: set[str]
    ) -> None:
        workflow_id = _str(settings.get("workflow_id"))
        if workflow_id is None or workflow_id in seen:
            return  # a settings problem, or a workflow already being read
        if depth > _MAX_DEPTH:
            self.add(step, None, _TOO_DEEP, f"step {step} (workflow {workflow_id}, not read)", None)
            return
        try:
            called = _object(
                await self.ctx.call("workflows.get", path={"workflow_id": workflow_id})
            )
            nodes = _nodes(_graph(called))
        except Failure:
            fix = _SUB_UNREADABLE.format(workflow=workflow_id)
            self.add(step, None, fix, f"step {step} (workflow {workflow_id}, not read)", None)
            return
        if called.get("state") != "published" or called.get("unpublished_changes") is True:
            # M08 pins the step to the called workflow's published version; its draft, read
            # here, is not what runs (oaf-api m08_workflows/publish.py ``subworkflows``).
            name = _str(called.get("name")) or workflow_id
            fix = _SUB_UNPUBLISHED.format(name=name)
            self.add(
                step, None, fix, f'step {step} (workflow "{name}" has unpublished changes)', None
            )
            return
        await self.steps(
            nodes, prefix=f"{step}/", depth=depth + 1, seen_workflows=seen | {workflow_id}
        )

    async def tool_step(self, step: str, slug: Any, settings: dict[str, Any]) -> None:
        # ``output.webhook`` names no tool: it is the platform's.
        tool_id = _FIXED_TOOLS.get(slug) or _str(as_dict(settings.get("tool")).get("tool_id"))
        if tool_id is None:
            return  # a settings problem the draft already names
        if slug == "output.message":
            # It declares no approval settings, so it asks on every run whatever its tool.
            self.add(step, tool_id, _MESSAGE_FIX, f"step {step} ({tool_id})", None)
            return
        changes = await _changes_something(self.ctx, tool_id, self.effects)
        if changes is False:
            return
        fix = _STEP_FIX.format(step=step)
        if changes is None:
            # M9 fails closed on a tool M05 cannot describe: it waits whatever its settings.
            fix = f"{_UNREADABLE.format(tool=tool_id)}; {fix}, and if it still waits, replace it"
        elif settings.get("approval_off") is True and settings.get("safe_after_untrusted") is True:
            return
        self.add(step, tool_id, fix, f"step {step} ({tool_id})", None)


def waits_fingerprint(workflow_id: str, revision: int, waits: list[dict[str, str]]) -> str:
    """What ``runs_wait_accepted`` must repeat: the workflow, its revision and every wait."""
    body = json.dumps(
        {"workflow_id": workflow_id, "revision": revision, "waits": waits},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


async def request_publish(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    return await _request(
        ctx,
        "workflows.request_publish",
        "publishWorkflow",
        args,
        subject="Publish this workflow",
        confirmed_body={},
        if_match=True,
    )


def triggers_digest(version: int) -> str:
    """What a trigger card's ``request_digest`` binds: the published version (M08
    ``triggers_request_digest``, canonical JSON of ``{"version": ...}``)."""
    canonical = json.dumps({"version": version}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def request_triggers(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """Start (``enabled``) or stop every trigger of the live version, on a person's card
    (M15 *Amendments (2026-11-28, OpenAgenticFramework#657)*).

    The direction is the operation the card confirms, so an approved stop can never start, and the
    card's ``request_digest`` is the published version, so a card given at v1 is never used at v2:
    the call is made only with the version that is live now, and only when the card names it."""
    tool = "workflows.request_triggers"
    workflow_id, enabled = args["workflow_id"], args["enabled"]
    verb, step, operation = (
        ("Start", "start", "startWorkflowTriggers")
        if enabled
        else ("Stop", "stop", "stopWorkflowTriggers")
    )
    action_id = args.get("action_id")
    if action_id is None:
        workflow = _object(await ctx.call("workflows.get", path={"workflow_id": workflow_id}))
        _, revision = _identity(workflow)
        version = _live_version(workflow)
        name = workflow.get("name") if isinstance(workflow.get("name"), str) else workflow_id
        effect = (
            "Every trigger of it is turned on, one that was turned off by hand included."
            if enabled
            else "Every trigger of it is turned off; the workflow stays published."
        )
        reason = args.get("reason")
        shown = f"{verb} the triggers of {name}, published version {version}. {effect}"
        created = _object(
            await ctx.call(
                tool,
                body={
                    "kind": "assistant_change",
                    "run_id": ctx.run_id,
                    "subject": f"{verb} the triggers of version {version}: {name}",
                    "description": f"{shown}\n\n{reason}" if reason else shown,
                    "confirms": {
                        "operation_id": operation,
                        "target_kind": _TARGET,
                        "target_id": workflow_id,
                        "revision": revision,
                        "request_digest": triggers_digest(version),
                    },
                },
            )
        )
        answer = {"action_id": _id(created), "version": version}
        if created.get("status") == "approved":
            # Answered at creation by the rule that waives a change-risk card
            # (OpenAgenticFramework#572, #634): nothing waits for anybody.
            who = approved_by(created)
            return {
                "status": "approved",
                **answer,
                "approved_by": who["approved_by"],
                "note": f"{who['note']} {CALL_AGAIN}",
            }
        return {"status": "waiting_for_approval", **answer}

    action = _object(await ctx.call(f"{tool}.status", path={"action_id": action_id}))
    confirms = as_dict(action.get("confirms"))
    if not (
        action.get("id") == action_id
        and action.get("kind") == "assistant_change"
        and confirms.get("operation_id") == operation
        and confirms.get("target_kind") == _TARGET
        and confirms.get("target_id") == workflow_id
        and action.get("created_by_run") == ctx.run_id
        and isinstance(confirms.get("request_digest"), str)
    ):
        raise Failure("tool.input_invalid", "that pending action does not confirm this request")
    status = action.get("status")
    if status == "open":
        return {"status": "waiting_for_approval", "action_id": action_id}
    if status != "approved":
        return {"status": status if isinstance(status, str) else "rejected"}
    if action.get("used_at") is not None:
        return {"status": "already_used", "action_id": action_id}
    workflow = _object(await ctx.call("workflows.get", path={"workflow_id": workflow_id}))
    version = _live_version(workflow)
    if confirms["request_digest"] != triggers_digest(version):
        raise Failure("workflow.live_version_changed", _TRIGGERS_REFUSED["version"])
    try:
        done = await ctx.call(
            f"{tool}.{step}",
            path={"workflow_id": workflow_id},
            body={"version": version, "approved_action_id": action_id},
        )
    except OutcomeUnknown:
        # Not a refusal: the executor reports the outcome unknown (OpenAgenticFramework#629).
        raise
    except Failure as failure:
        known = {
            "workflow.live_version_changed": "version",
            "workflow.not_published": "stopped",
            "pending_action.changed_since_approval": "draft",
            # The draft moved: M09 compares the card's revision with the draft's.
            "pending_action.not_approved": "draft",
            "pending_action.already_used": "used",
        }.get(failure.code)
        text = (
            _TRIGGERS_REFUSED[known]
            if known
            else (
                f"the platform refused this ({failure.code}): whether the triggers changed is not "
                "known from here. Tell the person it failed with that reason and to look at the "
                "workflow's triggers; do not ask again on your own"
            )
        )
        raise Failure(failure.code, text) from failure
    return {
        "status": "done",
        "action_id": action_id,
        "version": version,
        "result": _object(done),
        **approved_by(action),
    }


#: What the assistant is told when a confirmed start or stop changed nothing, and the next step.
_TRIGGERS_REFUSED = {
    "version": (
        "no trigger changed: another version of the workflow is live now than the one that was "
        "approved. Tell the person; if they still want it, ask once more without action_id"
    ),
    "stopped": (
        "no trigger changed: the workflow is not published. Tell the person; publishing it is what "
        "starts its triggers"
    ),
    "draft": (
        "no trigger changed: that approval is not for the workflow as it is now. Tell the person; "
        "if they still want it, ask once more without action_id"
    ),
    "used": (
        "that approval has already been used, so it changes nothing more. Tell the person; do not "
        "ask again on your own"
    ),
}


def _live_version(workflow: dict[str, Any]) -> int:
    version = workflow.get("published_version")
    if (
        workflow.get("state") != "published"
        or not isinstance(version, int)
        or isinstance(version, bool)
    ):
        raise Failure("workflow.not_published", _TRIGGERS_REFUSED["stopped"])
    return version


#: A publish asked for after a test that succeeded with nothing in its output (an RSS workflow
#: build, 8 Dec 2026: the join wrote "[]" and the assistant published it anyway).
_TEST_OUTPUT_EMPTY = (
    "No publish card was created: the latest test run ({run_id}) succeeded but its output is "
    "empty. Find the step where the items were lost (runs.events), fix it and test again; if you "
    "cannot, tell the person what is empty and why."
)


class _AgentNotLive(Exception):
    """A test asked for while a step's agent has no published version, or one without its draft's
    changes: what the step would run is not what was built."""

    def __init__(self, node: str, agent_id: str, name: str, agent: dict[str, Any]) -> None:
        super().__init__(agent_id)
        self.node, self.agent_id, self.name, self.agent = node, agent_id, name, agent


#: What the test request answers when it asked for its step's agent to be published instead.
_PUBLISH_ASKED = (
    'No test was started. Step {node} runs the agent "{name}", whose draft is not published, so '
    "this asked a person to publish that agent instead: action_id {action}, kind agent publish. "
    "{next}"
)
_PUBLISH_WAITS = (
    "It waits for their approval. Once approved, call agents.request_publish with agent_id {agent} "
    "and action_id {action}, then ask for the test again."
)
_PUBLISH_APPROVED = (
    "It was approved automatically: call agents.request_publish with agent_id {agent} and "
    "action_id {action} now, then ask for the test again."
)


#: The test request given back the agent-publish action it asked for (a build on 8 Dec 2026: the
#: assistant passed that id to workflows.request_test_run, read "does not confirm this request" as
#: a stuck approval, and asked the person to clear it).
_AGENT_PUBLISH_STATE = {
    "done": (
        "action_id {action} was the agent's publish, and it is done. Ask for the test now with "
        "workflows.request_test_run without action_id."
    ),
    "open": "action_id {action} is the agent's publish, and it still waits for approval.",
    "approved": (
        "action_id {action} is the agent's publish, approved and not used yet: call "
        "agents.request_publish with agent_id {agent} and this action_id, then ask for the test."
    ),
}


def _agent_publish_state(action: dict[str, Any], action_id: str, agent: Any) -> dict[str, Any]:
    status = action.get("status")
    if status == "approved" and action.get("used_at") is not None:
        state, answer = "done", "already_used"
    elif status == "approved":
        state, answer = "approved", "approved"
    elif status == "open":
        state, answer = "open", "waiting_for_approval"
    else:
        return {"status": status if isinstance(status, str) else "rejected"}
    note = _AGENT_PUBLISH_STATE[state].format(action=action_id, agent=agent)
    out: dict[str, Any] = {"status": answer, "action_id": action_id, "note": note}
    if isinstance(agent, str):
        out["publishes_agent"] = agent
    return out


async def _ask_agent_publish(ctx: Ctx, tool: str, needed: _AgentNotLive) -> dict[str, Any]:
    """The publish card for the agent a test needs, as ``agents.request_publish`` creates it, and
    an answer naming that card so nothing is said to wait that does not exist."""
    _, revision = _identity(needed.agent)
    test = await latest_test(ctx, "agent", needed.agent_id)
    # The rule ``agents.request_publish`` confirms this card by, or its approval could not be used.
    refusal = test_refusal(test, kind="agent", required=needs_a_test(ctx.mode), step="ask")
    if refusal is not None:
        raise Failure("workflow.reference_not_published", refusal)
    created = _object(
        await ctx.call(
            tool,
            body={
                "kind": "assistant_change",
                "run_id": ctx.run_id,
                "subject": f"Publish this agent: {needed.name}",
                "description": f"Publish this agent at revision {revision}.\n\n{card_line(test)}",
                "confirms": {
                    "operation_id": "publishAgent",
                    "target_kind": "agent",
                    "target_id": needed.agent_id,
                    "revision": revision,
                },
            },
        )
    )
    action = _id(created)
    approved = created.get("status") == "approved"
    follow = (_PUBLISH_APPROVED if approved else _PUBLISH_WAITS).format(
        agent=needed.agent_id, action=action
    )
    return {
        "status": "approved" if approved else "waiting_for_approval",
        "action_id": action,
        "publishes_agent": needed.agent_id,
        "note": _PUBLISH_ASKED.format(
            node=needed.node, name=needed.name, action=action, next=follow
        ),
    }


#: A step whose agent has a draft newer than the version the step runs (an RSS workflow build, 8 Dec
#: 2026: the classifier's draft returned ``items``, its published version one item, and the test
#: ran the published one and succeeded with an empty result).
_AGENT_DRAFT_NEWER = (
    'step {node} runs version {version} of the agent "{name}", which has unpublished changes this '
    "workflow will not use until the agent is published: call agents.request_publish with "
    "agent_id {agent}"
)


#: A step whose agent has no tools (an RSS workflow build, 8 Dec 2026: the step was given the two
#: feed addresses, had no rss.read, and "classified" the addresses themselves; the test succeeded).
_AGENT_NO_TOOLS = (
    'step {node} uses the agent "{name}", which has no tools, so it cannot read a link it is '
    "given. To read a feed or page, add rss.read or web.fetch (agents.add_tool), put the host in "
    "its allowed_hosts and publish the agent"
)


#: The tools that reach a site by its host, which an agent may call only on its allowed hosts.
_WEB_TOOLS = ("rss.read", "web.fetch", "http.get", "http.request")
_AGENT_NO_HOSTS = (
    'step {node} uses the agent "{name}", whose {tool} has no allowed host, so it reaches no site: '
    "put the hosts it reads in its allowed_hosts (agents.update_draft) and publish the agent"
)


#: An agent step given a web address to read, by an agent that lacks what reading it takes (an RSS
#: workflow build, 8 Dec 2026: the classifier was published with no rss.read, then with one but
#: answering one category per feed, and each test ran it again).
_AGENT_CANNOT_READ = (
    'step {node} gives the agent "{name}" a web address to read, and the agent lacks {missing}: '
    "add it and publish the agent"
)
_ADDRESS_TASK = re.compile(r"\s*item\.(url|link|href|feed|feed_url|address)\s*")


def _addressed(workflow: dict[str, Any], node_id: Any) -> bool:
    """Whether an edge into ``node_id`` maps a bare address field (``item.url``) as its task."""
    try:
        edges = _edges(_graph(workflow))
    except Failure:
        return False
    for edge in edges:
        fields = as_dict(as_dict(edge.get("mapping")).get("fields"))
        task = fields.get("task")
        if (
            edge.get("to_node") == node_id
            and isinstance(task, str)
            and _ADDRESS_TASK.fullmatch(task)
        ):
            return True
    return False


def _agent_reach(node: Any, name: str, agent: dict[str, Any], addressed: bool) -> list[str]:
    """What a step's agent lacks to read the sites it is given: with an address as its task, a
    web tool, an allowed host and an output schema with a list; otherwise only that a tool-less
    agent cannot read a link, and a web tool with no host reaches nothing."""
    tools = agent.get("tools")
    if not isinstance(tools, list):
        return []
    web = [
        t.get("tool_id") for t in tools if isinstance(t, dict) and t.get("tool_id") in _WEB_TOOLS
    ]
    hosts = agent.get("allowed_hosts")
    if addressed:
        schema = as_dict(agent.get("output_schema"))
        listed = any(
            as_dict(p).get("type") == "array" for p in as_dict(schema.get("properties")).values()
        )
        missing = [
            text
            for lacks, text in (
                (not web, "rss.read or web.fetch (agents.add_tool)"),
                (hosts == [], "the sites' hosts in allowed_hosts"),
                (not listed, "an output_schema with an items list of the fields asked"),
            )
            if lacks
        ]
        if not missing:
            return []
        return [_AGENT_CANNOT_READ.format(node=node, name=name, missing=", ".join(missing))]
    if tools == []:
        return [_AGENT_NO_TOOLS.format(node=node, name=name)]
    if web and hosts == []:
        return [_AGENT_NO_HOSTS.format(node=node, name=name, tool=web[0])]
    return []


async def _agents_behind(
    ctx: Ctx,
    workflow: dict[str, Any],
    *,
    test: bool = False,
    docs: dict[str, dict[str, Any] | None] | None = None,
) -> str | None:
    """A warning naming each ``agent.published`` step whose agent has unpublished changes, or
    ``None``. M08 pins each such step to its agent's **published** version when a test starts or
    the workflow is published (oaf-api ``m08_workflows/service.py`` ``current_published``), so
    edits to the agent's draft are not what the workflow runs. It warns and never refuses.

    With ``test``, a test is refused before its card when a step's agent has no published version
    at all (OpenAgenticFramework#733): M08 leaves out a step it cannot pin, so the run then fails
    ``agent_not_pinned``. Each agent is read as ``agents.get`` reads it; ``current_version`` is its
    published version. Without ``test`` an agent that cannot be read is left out of the warning,
    which is a hint, never a reason to refuse the read or the request. ``docs`` keeps each agent as
    read (``None``: refused), so the publish check reads it once."""
    docs = {} if docs is None else docs
    lines: list[str] = []
    nodes = _graph(workflow).get("nodes")
    for node in (as_dict(n) for n in (nodes if isinstance(nodes, list) else [])):
        if as_dict(node.get("kind")).get("slug") != "agent.published":
            continue
        agent_id = _str(as_dict(node.get("settings")).get("agent_id"))
        if agent_id is None:
            continue  # a settings problem, which the draft's problems already name
        if agent_id not in docs:
            try:
                docs[agent_id] = _object(await ctx.call("agents.get", path={"agent_id": agent_id}))
            except Failure:
                if test:
                    raise
                docs[agent_id] = None
        agent = docs[agent_id]
        if agent is None:
            continue
        name = _str(agent.get("name")) or agent_id
        lines += _agent_reach(node.get("id"), name, agent, _addressed(workflow, node.get("id")))
        version = agent.get("current_version")
        if test and (version is None or agent.get("unpublished_changes") is True):
            # An RSS workflow build (8 Dec 2026): told to publish the agent first, the assistant
            # tested the old version again, or said it had asked to publish it and waited for an
            # approval that did not exist. The test request asks for the publish itself.
            raise _AgentNotLive(str(node.get("id")), agent_id, name, agent)
        if version is None:
            continue
        if agent.get("unpublished_changes") is True:
            lines.append(
                _AGENT_DRAFT_NEWER.format(
                    node=node.get("id"), version=version, name=name, agent=agent_id
                )
            )
    return f"Warning: {'; '.join(lines)}." if lines else None


def _with_warning(note: str | None, warning: str | None) -> dict[str, str]:
    """``note`` for an answer, the warning first so it is read; nothing when both are empty."""
    joined = " ".join(part for part in (warning, note) if part)
    return {"note": joined} if joined else {}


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
    workflow_id = args["workflow_id"]
    action_id = args.get("action_id")
    if action_id is None:
        workflow = _object(await ctx.call("workflows.get", path={"workflow_id": workflow_id}))
        _, revision = _identity(workflow)
        if (
            operation == "publishWorkflow"
            and workflow.get("state") == "published"
            and workflow.get("unpublished_changes") is not True
        ):
            # A published workflow's draft is the draft of its next version (#597), so a card is
            # created only when M08 says it differs from the live version
            # (``unpublished_changes``, OpenAgenticFramework#656). With nothing changed another
            # card would publish the same thing again, and asking again after a refused confirm
            # is how a run piled up approved publish cards (OpenAgenticFramework#562). A platform
            # that sends no ``unpublished_changes`` is read as unchanged. No card is created.
            raise Failure("workflow.published_read_only", _already_published(workflow))
        problems = workflow.get("problems")
        if isinstance(problems, list) and problems:
            # OpenAgenticFramework#628: M08 refuses to freeze a draft with any graph problem, for
            # a test as for a publish, so a card would only spend an approval on a refusal whose
            # details the model never saw. It gets the problems, fields included, instead.
            raise Failure(
                "workflow.graph_invalid",
                _DRAFT_HAS_PROBLEMS.format(problems=describe_problems(problems)),
            )
        agents: dict[str, dict[str, Any] | None] = {}
        try:
            warning = await _agents_behind(
                ctx, workflow, test=operation == "startWorkflowTestRun", docs=agents
            )
        except _AgentNotLive as needed:
            return await _ask_agent_publish(ctx, tool, needed)
        test: dict[str, Any] | None = None
        if operation == "publishWorkflow":
            # OpenAgenticFramework#750: no card until the draft's latest test run has ended and
            # succeeded, and the card says only what the platform read about that run. Before
            # M08's own gate below, so a test still running is named as running.
            test = await latest_test(ctx, _TARGET, workflow_id)
            refusal = test_refusal(test, kind="workflow", required=True, step="ask")
            if refusal is not None:
                return {"status": "test_not_passed", **_test_run(test), "note": refusal}
            if test is not None and test is not NOT_REACHED:
                run = _object(await ctx.call("runs.get", path={"run_id": test["run_id"]}))
                if empty_output(run):
                    note = _TEST_OUTPUT_EMPTY.format(run_id=test["run_id"])
                    return {"status": "test_output_empty", **_test_run(test), "note": note}
            gate = _test_gate(workflow)
            if gate is not None:
                # OpenAgenticFramework#628: M08 refuses to publish a draft whose latest completed
                # test did not pass, and only a person may override that. No card is created for a
                # publish that would be refused; the model tests and fixes instead.
                raise Failure("workflow.test_not_passed", gate)
            description = f"{subject} at revision {revision}.\n\n{card_line(test)}"
            triggers, waits, lines = await runs_that_will_wait(ctx, workflow, agents)
            fingerprint = waits_fingerprint(workflow_id, revision, waits)
            if waits and args.get("runs_wait_accepted") != fingerprint:
                # Accepted only with the fingerprint a runs_will_wait answer gave for exactly
                # these waits on exactly this revision: a first call cannot skip the question,
                # and a draft or agent that changed since is asked about again.
                return {
                    "status": "runs_will_wait",
                    "waits": waits,
                    "accept_with": fingerprint,
                    "note": _RUNS_WILL_WAIT.format(triggers=", ".join(triggers)),
                }
            if waits:
                description = (
                    f"{description}\n\nEvery run of this workflow will stop and wait for a person "
                    f"to approve: {'; '.join(lines)}."
                )
        else:
            description = args.get("reason") or f"{subject} at revision {revision}."
        if warning is not None:
            description = f"{description}\n\n{warning}"
        name = workflow.get("name") if isinstance(workflow.get("name"), str) else workflow_id
        if binding is not None and confirmed_body.get("input_source") == "trigger":
            description = (
                f"{description}\n\nInput: {TRIGGER_SAMPLE_SHOWN}\n{BINDING_PREFIX}{binding}"
            )
        elif binding is not None:
            shown = json.dumps(confirmed_body, sort_keys=True, ensure_ascii=False)
            if len(shown) > _SHOWN_INPUT_CHARS:
                # The person is told they are not seeing all of it; the digest below still binds
                # the whole input.
                hidden = len(shown) - _SHOWN_INPUT_CHARS
                shown = f"{shown[:_SHOWN_INPUT_CHARS]}... (and {hidden} more characters)"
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
                        "target_id": workflow_id,
                        "revision": revision,
                        # M9 then refuses a call whose body differs (oaf-kernel#204, oaf-api#527);
                        # the description line alone binds only this tool, not the API.
                        **({"request_digest": binding} if binding is not None else {}),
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
                **_with_warning(f"{who['note']} {CALL_AGAIN}{not_started(binding)}", warning),
                **_test_run(test),
            }
        waiting = {
            "status": "waiting_for_approval",
            "action_id": _id(created),
            "revision": revision,
            **_test_run(test),
        }
        waiting.update(_with_warning(TEST_NOT_STARTED if binding is not None else None, warning))
        return waiting

    action = _object(await ctx.call(f"{tool}.status", path={"action_id": action_id}))
    confirms = as_dict(action.get("confirms"))
    ours = (
        action.get("id") == action_id
        and action.get("kind") == "assistant_change"
        and confirms.get("operation_id") == operation
        and confirms.get("target_kind") == _TARGET
        and confirms.get("target_id") == workflow_id
        # Made by this run exactly: an action naming no run (or another) is never used.
        and action.get("created_by_run") == ctx.run_id
        and isinstance(confirms.get("revision"), int)
    )
    if not ours:
        if (
            operation == "startWorkflowTestRun"
            and confirms.get("operation_id") == "publishAgent"
            and action.get("created_by_run") == ctx.run_id
        ):
            return _agent_publish_state(action, action_id, confirms.get("target_id"))
        raise Failure("tool.input_invalid", "that pending action does not confirm this request")
    status = action.get("status")
    if status == "open":
        return {"status": "waiting_for_approval", "action_id": action_id}
    if status != "approved":
        return {"status": status if isinstance(status, str) else "rejected"}
    if action.get("used_at") is not None:
        return {"status": "already_used", "action_id": action_id}
    if operation == "publishWorkflow":
        # Again before the publish: a test asked for since the approval may still be running or
        # may have failed. The approval is not used, so the same one works once it succeeds.
        latest = await latest_test(ctx, _TARGET, workflow_id)
        refusal = test_refusal(latest, kind="workflow", required=True, step="confirm")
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
            path={"workflow_id": workflow_id},
            body={**confirmed_body, "approved_action_id": action_id},
            if_match=confirms["revision"] if if_match else None,
        )
    except OutcomeUnknown:
        # Nobody said what happened to it, so no refusal's words fit: never "nothing was
        # published", and the executor reports the outcome unknown (OpenAgenticFramework#629).
        raise
    except Failure as failure:
        if failure.code == "workflow.locked":
            # The approval is not used up by a refused call: the same one works afterwards.
            raise Failure("workflow.locked", LOCKED) from failure
        if operation == "publishWorkflow":
            raise await _publish_refused(
                ctx, tool, action_id, confirms["revision"], failure
            ) from None
        if failure.code == "workflow.graph_invalid" and failure.details.get("problems"):
            listed = describe_problems(failure.details["problems"])
            raise Failure(failure.code, _TEST_NOT_STARTED.format(problems=listed)) from failure
        raise
    result = _object(answer)
    done: dict[str, Any] = {"status": "done", "action_id": action_id, "result": result}
    who = approved_by(action)
    if operation == "startWorkflowTestRun":
        run_id = result.get("run_id")
        if isinstance(run_id, str) and run_id:
            done["run_id"] = run_id
        who["note"] = f"{who['note']} {read_the_test(run_id)}"
    return {**done, **who}


#: What the assistant is told when a confirmed publish is refused before anything was published,
#: by code (OpenAgenticFramework#562). Each says that nothing was published, why, and the one next
#: step, so a refusal is not read as "ask again".
_NOT_PUBLISHED = {
    "workflow.stale_draft": (
        "nothing was published: the draft changed after the person approved revision {revision}, "
        "and a publish only ever publishes what was approved. Make no more edits, then ask once "
        "more with workflows.request_publish without action_id and wait for that approval"
    ),
    "pending_action.changed_since_approval": (
        "nothing was published: the draft changed after the person approved revision {revision}, "
        "and a publish only ever publishes what was approved. Make no more edits, then ask once "
        "more with workflows.request_publish without action_id and wait for that approval"
    ),
    "workflow.tests_failed": (
        "nothing was published: the workflow's tests are failing. Do not ask to publish again "
        "until they pass; tell the person which tests fail"
    ),
    "workflow.test_not_passed": (
        "nothing was published: the latest test of this draft did not pass, and the platform "
        "publishes only after a passing test of what is published. Test it with "
        "workflows.request_test_run, fix what fails, and ask once more only after a test passes"
    ),
    "workflow.graph_invalid": (
        "nothing was published: the workflow's graph has a problem. Read it with workflows.get, "
        "fix the problems it lists, then ask once more with workflows.request_publish"
    ),
    "pending_action.not_approved": (
        "nothing was published: that approval cannot be used for this publish. Do not ask again "
        "on your own; tell the person and let them decide"
    ),
    "workflow.published_read_only": (
        "this approval published nothing because the workflow is already published (by an "
        "earlier approval or by a person). Do not ask again: tell the person it is published"
    ),
    "pending_action.already_used": (
        "that approval has already been used, so it publishes nothing more. Read the workflow "
        "with workflows.get to see whether it is published; do not ask again"
    ),
}
_UNKNOWN = (
    "the platform refused the publish ({code}) and whether it was published could not be read. "
    "Read the workflow with workflows.get: if its state is published, tell the person it is "
    "published; otherwise tell the person the publish failed with {code}. Do not ask again"
)
_NOT_PUBLISHED_OTHER = (
    "nothing was published: the platform refused the publish ({code}). Do not ask to publish "
    "again; tell the person the publish failed with {code}"
)


#: What each rule of a refused quick agent's ``details.reason`` means and what to do about it
#: (OpenAgenticFramework#769), after the setting it names. ``{supported}`` and ``{keep}`` are
#: filled from the refusal for ``unsupported`` only.
_QUICK_RULES = {
    "required": "is missing. {required}",
    "invalid": "is not valid. Read the agent.quick settings schema in node_kinds.list",
    "not_allowed": (
        "is not something an inline agent takes: it takes prompt, model and settings only. An "
        "output schema, tools or examples need a published agent"
    ),
    "not_found": (
        "names a model or provider this workspace does not have. Pick one from "
        "providers.list_models"
    ),
    # ``{keep}`` names what to keep: the engine's own settings the step may set, or, when the
    # engine takes none, that settings are left out.
    "unsupported": "is not a setting the minimal engine takes (it takes: {supported}). {keep}",
    "provider_unsupported": (
        "is a provider the minimal engine cannot use. Pick a model on another provider from "
        "providers.list_models"
    ),
}
#: What a missing setting needs, by the setting named.
_QUICK_REQUIRED = {
    "quick_agent": "An inline agent step needs quick_agent with a prompt and a model",
    "quick_agent.prompt": "Give it the instructions the inline agent follows",
    "quick_agent.model": "Give it a provider_id and model_name pair from providers.list_models",
    "quick_agent.model.provider_id": "Give it a provider_id from providers.list_models",
    "quick_agent.model.model_name": "Give it a model_name from providers.list_models",
}
_QUICK_FIX = (
    "To fix it: read the step with workflows.get, change it with workflows.update_node, sending "
    "the whole settings object with the corrected quick_agent (settings replaces the step's "
    "settings, and its connections and their mappings are kept), test the draft with "
    "workflows.request_test_run (a changed draft must pass a test first), then ask once more "
    "with workflows.request_publish."
)
#: The fix for ``not_allowed``: the step becomes a published agent's step, not a quick agent.
_QUICK_FIX_PUBLISHED = (
    "To fix it: create the agent with agents.create and publish it with agents.request_publish, "
    "read the step and its connections with workflows.get, remove the step with "
    "workflows.remove_node (which also removes its connections), add an agent.published step "
    "with that agent_id under the same id and mode with workflows.add_node, connect it again "
    "exactly as before, mappings included, test the draft with workflows.request_test_run, then "
    "ask once more with workflows.request_publish."
)
_QUICK_UNREADABLE = (
    "nothing was published: the platform refused the publish (workflow.quick_agent_invalid) for "
    "step {node}, and the platform's refusal details could not be read. Do not ask to publish "
    "again; tell the person the publish failed with workflow.quick_agent_invalid."
)
_QUICK_NO_ENGINE = (
    "this installation has no engine to run an inline agent on, so nothing in the step can fix "
    "it. Do not ask to publish again; tell the person the publish failed with "
    "workflow.quick_agent_invalid."
)


def quick_agent_text(details: dict[str, Any]) -> str | None:
    """A refused quick agent as the step, the setting, the rule and the fix
    (OpenAgenticFramework#769), from names only; ``None`` when the step, the setting or the rule
    is not one this box can say, and then the refusal is said by its code alone."""
    node, setting, reason = (
        _name(details.get("node_id")),
        _name(details.get("setting")),
        details.get("reason"),
    )
    if node is None or setting is None or not isinstance(reason, str):
        return None
    head = f"nothing was published: the inline agent of step {node} was refused "
    head += "(workflow.quick_agent_invalid): "
    if reason == "engine_not_found":
        return head + _QUICK_NO_ENGINE
    rule = _QUICK_RULES.get(reason)
    if rule is None:
        return None
    if reason == "required":
        rule = rule.format(required=_QUICK_REQUIRED.get(setting, "Add it"))
    if reason == "unsupported":
        # Both lists are read whole or not at all: an entry dropped would hide a setting still
        # refused, and a missing ``supported`` said as "none" would invent what the engine takes.
        unsupported, supported = (
            _names(details.get("unsupported")),
            _names(details.get("supported")),
        )
        if unsupported is None or supported is None:
            return _QUICK_UNREADABLE.format(node=node)
        refused = [f"quick_agent.settings.{n}" for n in unsupported] or [setting]
        listed = ", ".join(refused)
        keep = (
            f"Remove only {listed}, and keep any of {', '.join(supported)} the step sets"
            if supported
            else f"Remove {listed}: the engine takes no settings, so leave settings out"
        )
        rule = rule.format(supported=", ".join(supported) or "none", keep=keep)
    fix = _QUICK_FIX_PUBLISHED if reason == "not_allowed" else _QUICK_FIX
    return f"{head}{setting} {rule}. {fix}"


def _names(value: Any) -> list[str] | None:
    """``value`` when it is a list of plain names (an empty one included), else ``None``."""
    if not isinstance(value, list) or not all(_name(n) for n in value):
        return None
    return list(value)


async def _publish_refused(
    ctx: Ctx, tool: str, action_id: str, revision: int, failure: Failure
) -> Failure:
    """The refusal of a confirmed publish, in words that say whether it was published.

    **A refusal is not proof that nothing was published.** M08 commits the version only once the
    approval is used (a use whose commit then fails is a 5xx, an ``OutcomeUnknown``, which never
    reaches here), and only then asks M11 to turn the version's triggers on; when M11
    refuses, the answer is M11's error with ``version`` and ``triggers_inactive`` in its details
    and the version stays published (M08 section 3 step 12). Told only "refused", the assistant
    asked again and again (OpenAgenticFramework#562). So the details are read, and failing them
    the approval: one that is now used was used by the transaction that published."""
    details = failure.details
    if details.get("triggers_inactive") is True:
        version = details.get("version")
        return Failure(failure.code, _published_without_triggers(failure.code, version))
    try:
        action = _object(await ctx.call(f"{tool}.status", path={"action_id": action_id}))
    except Failure:
        return Failure(failure.code, _UNKNOWN.format(code=failure.code))
    if action.get("used_at") is not None:
        return Failure(failure.code, _published_without_triggers(failure.code, None))
    if failure.code == "workflow.quick_agent_invalid":
        named = quick_agent_text(details)
        if named is not None:
            return Failure(failure.code, named)
    text = _NOT_PUBLISHED.get(failure.code, _NOT_PUBLISHED_OTHER)
    text = text.format(revision=revision, code=failure.code)
    if failure.code == "workflow.graph_invalid" and details.get("problems"):
        text = f"{text}. The problems: {describe_problems(details['problems'])}"
    return Failure(failure.code, text)


def _published_without_triggers(code: str, version: Any) -> str:
    which = f" as version {version}" if isinstance(version, int) else ""
    return (
        f"the workflow WAS published{which}, but the platform could not turn its triggers on "
        f"({code}), so nothing outside will start it yet. Do not ask to publish again: tell the "
        "person it is published and that its triggers are off"
    )


def _already_published(workflow: dict[str, Any]) -> str:
    version = workflow.get("published_version")
    which = f" as version {version}" if isinstance(version, int) else ""
    return (
        f"this workflow is already published{which}, and its draft has no changes since, so "
        "there is nothing new to publish. Do not ask again: tell the person it is published. To "
        "publish a next version, change the draft first, test it, then ask"
    )


def _test_run(test: dict[str, Any] | None) -> dict[str, Any]:
    return {} if test is None or test is NOT_REACHED else {"test_run": test}


# ---------------------------------------------------------------- shapes


def _object(answer: Answer) -> dict[str, Any]:
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    return answer.body


def _identity(workflow: dict[str, Any]) -> tuple[str, int]:
    workflow_id, revision = workflow.get("id"), workflow.get("revision")
    if not isinstance(workflow_id, str) or not isinstance(revision, int) or revision < 1:
        raise Failure("tool.output_invalid", "the API answered a workflow with no id or revision")
    return workflow_id, revision


def _id(value: dict[str, Any]) -> str:
    found = value.get("id")
    if not isinstance(found, str) or not found:
        raise Failure("tool.output_invalid", "the API answered no id")
    return found


def _graph(workflow: dict[str, Any]) -> dict[str, Any]:
    graph = workflow.get("graph")
    return graph if isinstance(graph, dict) else {}


def _nodes(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """The graph's nodes as ``updateWorkflowDraft`` takes them back: every field a person gave each
    one, copied so a change never edits the answer it was read from."""
    nodes = graph.get("nodes") or []
    if not isinstance(nodes, list) or not all(
        isinstance(n, dict) and isinstance(n.get("id"), str) for n in nodes
    ):
        raise Failure("tool.output_invalid", "the API answered a graph whose nodes have no ids")
    return [json.loads(json.dumps(n)) for n in nodes]


def _edges(graph: dict[str, Any]) -> list[dict[str, Any]]:
    edges = graph.get("edges") or []
    names = ("from_node", "from_port", "to_node", "to_port")
    if not isinstance(edges, list) or not all(
        isinstance(e, dict) and all(isinstance(e.get(k), str) for k in names) for e in edges
    ):
        raise Failure("tool.output_invalid", "the API answered a graph with an incomplete edge")
    return [json.loads(json.dumps(e)) for e in edges]


def _key(edge: dict[str, Any]) -> tuple[Any, Any, Any, Any]:
    return (edge.get("from_node"), edge.get("from_port"), edge.get("to_node"), edge.get("to_port"))
