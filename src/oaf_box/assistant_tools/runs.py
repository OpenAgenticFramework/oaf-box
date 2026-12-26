# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The run tools: ``runs.get`` and ``runs.events``, to explain a run (M15 rule 6; M09 section 3).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

A run's output and events carry what its tools read from outside and what its model wrote: both
tools' results are marked untrusted by the executor.
"""

import asyncio
import json
import re
import time
from typing import Any

from ._api import Ctx, Failure, pick

__all__ = [
    "ANSWER_MISMATCH",
    "EMPTY_OUTPUT",
    "ENDED",
    "FAILED_CALLS",
    "NOT_REACHED",
    "POLL_S",
    "SCHEMA_INVALID",
    "card_line",
    "empty_output",
    "events",
    "is_empty",
    "get",
    "latest_test",
    "test_refusal",
]

#: A run in one of these has ended; any other status may still change (M09 ``RunStatus``).
ENDED = frozenset({"succeeded", "failed", "cancelled", "timed_out"})
#: How often a wait reads the run again. Its schema bounds the wait itself (``wait_s`` <= 60).
POLL_S = 3.0
#: The wait's clock and sleep, replaced by the tests.
_clock = time.monotonic
_sleep = asyncio.sleep


async def get(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """One run when ``run_id`` is given, else a page of runs (``runs.get.list``).

    With ``wait_s`` (OpenAgenticFramework#741), the run is read again every ``POLL_S`` seconds
    until it has ended or ``wait_s`` seconds have passed, and the answer says which with
    ``ended``. On the beta tester the assistant read a 27-second test run nine times, each
    answered at once, and ended its turn before the run did. With ``wait_s`` and an ``agent_id``
    or ``workflow_id`` in place of ``run_id``, it waits for that draft's latest test run, and says
    how to start one when there is none (7 Dec 2026)."""
    if "run_id" in args:
        wait_s = args.get("wait_s")
        if wait_s is None:
            run = await _read(ctx, args["run_id"])
            return {"run": run, **await _notes(ctx, args["run_id"], run)}
        return await _wait(ctx, args["run_id"], wait_s)
    if "wait_s" in args:
        target = _target(args)
        if target is None:
            raise Failure("tool.input_invalid", "wait_s waits for one run: give its run_id")
        kind, target_id = target
        test = await latest_test(ctx, kind, target_id)
        if test is None:
            raise Failure("tool.input_invalid", _NO_TEST_YET.format(kind=kind, id=target_id))
        if test is NOT_REACHED:
            raise Failure("tool.input_invalid", _TEST_NOT_REACHED.format(kind=kind))
        return {**await _wait(ctx, test["run_id"], args["wait_s"]), "run_id": test["run_id"]}
    answer = await ctx.call(
        "runs.get.list",
        query=pick(args, "agent_id", "workflow_id", "status", "parent_run_id", "limit", "cursor"),
    )
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    return answer.body


async def _wait(ctx: Ctx, run_id: str, wait_s: int) -> dict[str, Any]:
    deadline = _clock() + wait_s
    while True:
        run = await _read(ctx, run_id)
        ended = run.get("status") in ENDED
        left = deadline - _clock()
        if ended or left <= 0:
            return {"run": run, "ended": ended, **await _notes(ctx, run_id, run)}
        await _sleep(min(POLL_S, left))


def _target(args: dict[str, Any]) -> tuple[str, str] | None:
    """The one agent or workflow a wait without ``run_id`` names, or ``None``."""
    named = [(kind, args[f"{kind}_id"]) for kind in ("agent", "workflow") if f"{kind}_id" in args]
    return named[0] if len(named) == 1 else None


#: A wait for an agent's or workflow's test that has none (7 Dec 2026: the assistant believed a
#: test had started that it had never called for, and asked the person for a run id).
_NO_TEST_YET = (
    "{kind} {id} has no test run yet. A test run starts only when you call "
    "{kind}s.request_test_run again with its action_id once it is approved; that answer gives "
    "the run_id to read"
)
_TEST_NOT_REACHED = (
    "the latest test run of this {kind} is not among its newest runs: read it with the run_id "
    "that {kind}s.request_test_run answered"
)


async def _read(ctx: Ctx, run_id: str) -> dict[str, Any]:
    answer = await ctx.call("runs.get", path={"run_id": run_id})
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    return answer.body


#: How many events an ended run is read for failed tool calls: pages and rows per page.
EVENT_PAGES = 5
EVENT_PAGE_ROWS = 200
#: Said with ``failed_tool_calls``: a run whose tool calls failed can still end ``succeeded``,
#: with empty or made-up output.
FAILED_CALLS = (
    "{count} tool call(s) in this run failed (failed_tool_calls). The run's output may be empty "
    "or made up because of it. Tell the person which tool failed and its code before saying "
    "anything about the result."
)


async def _failed_calls(ctx: Ctx, run_id: str, run: dict[str, Any]) -> dict[str, Any]:
    """The ended run's failed tool calls, as ``{failed_tool_calls, note}``, and a failed run's
    ``why_failed``; nothing when there are none or the run has not ended.
    ``events_not_all_read`` when the run has more events than ``EVENT_PAGES`` pages hold: what was
    not read was not looked at."""
    if run.get("status") not in ENDED:
        return {}
    failed: list[dict[str, Any]] = []
    found: dict[str, Any] = {}
    after: str | None = None
    url_steps: list[str] = []
    children: list[str] = []
    step_nodes: dict[str, str] = {}
    address_only: list[str] = []
    why: dict[str, Any] = {}
    for _ in range(EVENT_PAGES):
        page = await events(ctx, {"run_id": run_id, "limit": EVENT_PAGE_ROWS, **_after(after)})
        items = page.get("items")
        if not isinstance(items, list):
            raise Failure("tool.output_invalid", "the API answered no list of events")
        for item in items:
            payload = item.get("payload") if isinstance(item, dict) else None
            if isinstance(payload, dict):
                _gather_url_tasks(item.get("type"), payload, url_steps, children)
                _gather_address_only(item.get("type"), payload, step_nodes, address_only)
            if item.get("type") != "run.tool_call.completed" or not isinstance(payload, dict):
                continue
            error = payload.get("error")
            if isinstance(error, dict):
                failed.append(
                    {
                        "tool_id": payload.get("tool_id"),
                        "code": error.get("code"),
                        "message": error.get("message"),
                    }
                )
        if "why_failed" in page:
            why = {k: page[k] for k in ("why_failed", "note")}
        after = page.get("next_after")
        if len(items) < EVENT_PAGE_ROWS or not after:
            break
    else:
        found["events_not_all_read"] = True
    if failed:
        found.update(failed_tool_calls=failed, note=FAILED_CALLS.format(count=len(failed)))
    if address_only:
        note = ADDRESS_NOT_CONTENT.format(detail="; ".join(address_only))
        found["note"] = f"{found['note']} {note}" if "note" in found else note
    if url_steps and children and not await _any_tool_call(ctx, children):
        found["links_not_read"] = url_steps
        note = LINKS_NOT_READ.format(steps=", ".join(url_steps))
        found["note"] = f"{found['note']} {note}" if "note" in found else note
    if why and run.get("status") == "failed":
        note = f"{why['note']} {found['note']}" if "note" in found else why["note"]
        found.update(why_failed=why["why_failed"], note=note)
    return found


#: ``why_failed`` for the two failures about an agent's output schema, which are opposites and were
#: told apart by nobody (oaf-box#17): the assistant read ``request.validation field=schema`` as an
#: answer that did not match, and its ``at=`` as a field the answer should have had.
SCHEMA_INVALID = (
    "This run failed because the agent's own output schema (output_schema) is not a valid JSON "
    "Schema. The fault is {place}. The request was refused before the model was asked for its "
    "final answer, so no answer was produced: do not say that the model's answer did not match, or "
    "that a field was missing from it. If you wrote this output_schema earlier in this "
    "conversation, say so and offer to fix it before anything else."
)
_PLACE = (
    "at {at}: a place inside that schema, never a field the model should have answered "
    "(<redacted> stands for a field name in the schema)"
)
_PLACE_ROOT = "at the top level of that schema"
_PLACE_UNKNOWN = "somewhere in that schema: the run does not say where"
ANSWER_MISMATCH = (
    "This run failed because the model's final answer did not match the agent's output schema "
    "(output_schema). The schema itself was accepted."
)
#: The engine's line for a model call refused before any provider was asked, as ``key=value`` words
#: (oaf-engines ``_reason``). A line that quotes a provider has spaces and quotes in a value, so it
#: never matches: ``field=schema`` in a provider's own words is not this failure.
_REFUSED_REQUEST = re.compile(
    r"the model call failed: request\.validation((?: [a-z_]+=[A-Za-z0-9_.,$/<>()-]+)+)"
)


def _why_failed(payload: dict[str, Any]) -> dict[str, Any]:
    """``{why_failed, note}`` for a ``run.engine.failed`` event about the agent's output schema:
    the schema is invalid (with ``at``, the place inside it, when the run says it), or the answer
    did not match it. ``{}`` for any other failure, whose own code and message stand."""
    code, message = payload.get("code"), payload.get("message")
    if code == "engine.output_invalid":
        return {
            "why_failed": {"cause": "answer_did_not_match_output_schema"},
            "note": ANSWER_MISMATCH,
        }
    match = _REFUSED_REQUEST.fullmatch(message) if isinstance(message, str) else None
    if match is None:
        return {}
    said = dict(word.split("=", 1) for word in match.group(1).split())
    if said.get("field") != "schema" or "provider_status" in said:
        return {}
    why = {"cause": "agent_output_schema_invalid", "answer_produced": False}
    at = said.get("at")
    if at is None:
        place = _PLACE_UNKNOWN
    else:
        why["at_in_output_schema"] = at
        place = _PLACE_ROOT if at == "(root)" else _PLACE.format(at=at)
    return {"why_failed": why, "note": SCHEMA_INVALID.format(place=place)}


#: Said with ``links_not_read`` (an RSS workflow build, 8 Dec 2026): the agent step was given the
#: two feed addresses as its task, had no tool to read them, and classified the addresses.
#: The test succeeded and the assistant published a file of two made-up rows.
LINKS_NOT_READ = (
    "Step {steps} got only a web address and its agent called no tool, so this output is not the "
    "feed's or page's content. Give the agent rss.read or web.fetch and the host in its "
    "allowed_hosts, publish it, and test again before you say it works."
)
#: Said when a step looked for a field the items lack and they carry only a web address (an RSS
#: workflow build, 8 Dec 2026: three tests failed on ``item.title`` with "item has: url" and the
#: assistant kept mapping feed fields into the agent step, as if the address were the feed).
ADDRESS_NOT_CONTENT = (
    '{detail}: an address, not its content. Map {{"task": "item.url"}} into the agent step, '
    "give that agent rss.read or web.fetch, the host in its allowed_hosts and an output_schema "
    "with an items list, publish it, then test again."
)
_FIELD_MISSING = re.compile(r'field "([^"]+)" not found in item [0-9]+; item has: (.+)')
#: The fields that hold an address rather than content.
_ADDRESS_FIELDS = frozenset({"url", "link", "href", "feed", "feed_url", "source", "address"})


def _gather_address_only(
    kind: Any, payload: dict[str, Any], step_nodes: dict[str, str], found: list[str]
) -> None:
    """From one event: each step's node, and each step that failed looking for a field when its
    items held nothing but address fields."""
    step = payload.get("step_id")
    if kind == "run.step.started" and isinstance(step, str):
        node = payload.get("node_id")
        if isinstance(node, str):
            step_nodes[step] = node
        return
    if kind != "run.step.failed":
        return
    error = payload.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    if not (isinstance(error, dict) and error.get("code") == "expression.field_missing"):
        return
    match = _FIELD_MISSING.fullmatch(message.strip()) if isinstance(message, str) else None
    if match is None:
        return
    has = [f.strip() for f in match.group(2).split(",") if f.strip()]
    if not has or not set(has) <= _ADDRESS_FIELDS or match.group(1) in _ADDRESS_FIELDS:
        return
    node = step_nodes.get(step) if isinstance(step, str) else None
    where = f"Step {node}" if node else "A step"
    line = f'{where} looked for "{match.group(1)}" but its items have only {", ".join(has)}'
    if line not in found:
        found.append(line)


#: A task that is nothing but one web address.
_BARE_URL = re.compile(r"\s*https?://\S+\s*")
#: How many of a workflow run's agent step runs are read for their tool calls.
CHILD_RUNS_READ = 5


def _gather_url_tasks(
    kind: Any, payload: dict[str, Any], url_steps: list[str], children: list[str]
) -> None:
    """From one event of a workflow run: a step started with a bare web address as an item's
    ``task`` (an agent step's message), and each child run it started."""
    if kind == "run.child.started":
        child = payload.get("child_run_id")
        if isinstance(child, str) and _RUN_ID.fullmatch(child) and child not in children:
            children.append(child)
    elif kind == "run.step.started":
        given = payload.get("input")
        node = payload.get("node_id")
        tasks = (
            [i.get("task") for i in given if isinstance(i, dict)] if isinstance(given, list) else []
        )
        if (
            isinstance(node, str)
            and node not in url_steps
            and any(isinstance(t, str) and _BARE_URL.fullmatch(t) for t in tasks)
        ):
            url_steps.append(node)


async def _any_tool_call(ctx: Ctx, children: list[str]) -> bool:
    """Whether any of the first ``CHILD_RUNS_READ`` child runs started a tool call. A child whose
    events cannot be read counts as one that did, so nothing is said that was not seen."""
    for child in children[:CHILD_RUNS_READ]:
        try:
            page = await events(ctx, {"run_id": child, "limit": EVENT_PAGE_ROWS})
        except Failure:
            return True
        items = page.get("items")
        if not isinstance(items, list) or len(items) >= EVENT_PAGE_ROWS:
            return True
        if any(isinstance(e, dict) and e.get("type") == "run.tool_call.started" for e in items):
            return True
    return False


#: Said with ``empty_output``: a run that produced nothing still ends ``succeeded``.
EMPTY_OUTPUT = (
    "This run succeeded but its output is empty (empty_output): no items, no data and no answer, "
    "or only an empty list or file. "
    "Tell the person the run produced nothing before saying anything else about the result."
)


def is_empty(value: Any) -> bool:
    """Whether a run's output holds nothing: ``None``, a blank string, a string that is JSON for
    nothing (``"[]"``, ``"{}"``, ``"null"``), a file of at most 2 bytes (``{"$file", "size": 2}``,
    what saving ``[]`` makes), a list whose every item is empty, or an object whose every field is
    empty (``{}``, ``{"items": []}``, ``{"data": None, "file_ids": []}``). A number or a boolean
    is a value, and so is any other string or a larger file."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == "" or _json_for_nothing(value)
    if isinstance(value, list):
        return all(is_empty(item) for item in value)
    if isinstance(value, dict):
        size = value.get("size")
        if "$file" in value and isinstance(size, int) and not isinstance(size, bool):
            return size <= EMPTY_FILE_BYTES
        return all(is_empty(field) for field in value.values())
    return False


#: The largest file read as empty: ``[]`` and ``{}`` are 2 bytes.
EMPTY_FILE_BYTES = 2


def _json_for_nothing(text: str) -> bool:
    try:
        parsed = json.loads(text)
    except ValueError:
        return False
    return parsed is None or (isinstance(parsed, (list, dict)) and is_empty(parsed))


def empty_output(run: dict[str, Any]) -> bool:
    """A succeeded run whose output was kept and is empty. A run that kept no data
    (``summary_only``, or ``data_kept`` false) or answered no ``output`` field is not judged."""
    if run.get("status") != "succeeded" or "output" not in run:
        return False
    if run.get("summary_only") is True or run.get("data_kept") is False:
        return False
    return is_empty(run["output"])


async def _notes(ctx: Ctx, run_id: str, run: dict[str, Any]) -> dict[str, Any]:
    """What an ended run's answer adds: its failed tool calls, and ``empty_output`` with a note
    when it succeeded with nothing. Both notes are kept when both apply."""
    found = await _failed_calls(ctx, run_id, run)
    if empty_output(run):
        notes = [found["note"]] if "note" in found else []
        found.update(empty_output=True, note=" ".join([*notes, EMPTY_OUTPUT]))
    return found


def _after(after: str | None) -> dict[str, str]:
    return {} if after is None else {"after": after}


async def events(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """A page of events, and ``next_after``: the cursor to read the later ones from
    (OpenAgenticFramework#733). M9 answers ``{items, reset}`` and takes ``after`` as
    ``<epoch>.<seq>`` of the last event read; with no cursor in the answer the model guessed one
    (an event's id) and was refused ``run.event_cursor_invalid``. ``next_after`` is the last
    item's position, or the ``after`` it was given when there are no new events, and is left out
    when the run has none at all. A page holding the engine's failure over the agent's output
    schema also says which of the two it was (``_why_failed``)."""
    answer = await ctx.call(
        "runs.events", path={"run_id": args["run_id"]}, query=pick(args, "after", "limit")
    )
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    body = dict(answer.body)
    items = body.get("items")
    last = items[-1] if isinstance(items, list) and items else None
    if isinstance(last, dict) and _position(last.get("epoch")) and _position(last.get("seq")):
        body["next_after"] = f"{last['epoch']}.{last['seq']}"
    elif "after" in args:
        body["next_after"] = args["after"]
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and item.get("type") == "run.engine.failed":
            payload = item.get("payload")
            body.update(_why_failed(payload) if isinstance(payload, dict) else {})
    return body


def _position(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# ---------------------------------------------------------------- the draft's latest test


#: M09 ``RunStatus``: anything else in a ``listRuns`` row is not read as a status.
STATUSES = frozenset({"queued", "starting", "running", "waiting"}) | ENDED
#: How far back ``latest_test`` looks: pages of ``listRuns`` and rows per page (M09's maximum).
TEST_PAGES = 5
TEST_PAGE_ROWS = 200
#: What ``latest_test`` answers when the newest ``TEST_PAGES`` pages hold no draft test but more
#: runs follow: it could not look far enough, which is never "there is no test".
NOT_REACHED: dict[str, Any] = {"not_reached": True}
_RUN_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(Z|[+-][0-9]{2}:[0-9]{2})")


async def latest_test(ctx: Ctx, kind: str, target_id: str) -> dict[str, Any] | None:
    """The newest test of ``kind`` (``agent`` or ``workflow``) ``target_id``'s draft, as the
    platform lists it (OpenAgenticFramework#750): ``{run_id, status}`` and, once ended,
    ``ended_at``; ``None`` when the target has no test run at all, and ``NOT_REACHED`` when the
    newest ``TEST_PAGES`` pages hold none and more runs follow.

    ``listRuns`` is newest first (by queued time). A draft's test is a row with ``test`` true and
    no parent: a step's run inside a workflow test has one, and a published run is not a test.
    Only ids, statuses and times are taken from a row, each checked against its shape, so nothing
    a run wrote reaches the model or a card. A row whose status is not M09's is a failure, never
    a guess."""
    cursor: str | None = None
    for _ in range(TEST_PAGES):
        answer = await ctx.call(
            "runs.get.list",
            query={f"{kind}_id": target_id, "limit": TEST_PAGE_ROWS, "cursor": cursor},
        )
        body = answer.body
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            raise Failure("tool.output_invalid", "the API answered no list of runs")
        for row in body["items"]:
            if not isinstance(row, dict) or row.get("test") is not True:
                continue
            if row.get("parent_run_id") is not None:
                continue
            run_id, status = row.get("id"), row.get("status")
            if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
                raise Failure("tool.output_invalid", "the API listed a test run with no id")
            if status not in STATUSES:
                raise Failure("tool.output_invalid", "the API listed a test run with no status")
            found: dict[str, Any] = {"run_id": run_id, "status": status}
            ended_at = row.get("ended_at")
            if status in ENDED and isinstance(ended_at, str) and _TIMESTAMP.fullmatch(ended_at):
                found["ended_at"] = ended_at
            return found
        cursor = body.get("next_cursor")
        if not isinstance(cursor, str) or not cursor:
            return None
    return NOT_REACHED


#: Why no card was created, or nothing was published, by the latest test's state. ``{lead}`` is
#: one of ``_LEADS``; ``{run_id}`` and ``{status}`` are read from the platform.
_NOT_ENDED = (
    "{lead}the latest test run of this draft ({run_id}) has not ended (status {status}). Read it "
    "with runs.get, with its run_id and wait_s 60, until ended is true, and tell the person its "
    "result. "
)
_NOT_ENDED_NEXT = {
    "ask": "Ask to publish again only if it succeeded.",
    "confirm": "If it succeeded, call this tool again with the same action_id.",
}
_NOT_SUCCEEDED = {
    "ask": (
        "{lead}the latest test run of this draft ({run_id}) ended {status}. Read why with "
        "runs.events, fix the draft, test it again, and ask to publish only after a test succeeds."
    ),
    "confirm": (
        "{lead}the latest test run of this draft ({run_id}) ended {status}. Read why with "
        "runs.events, fix the draft, test it again, and ask to publish once more only after a "
        "test succeeds."
    ),
}
_NO_TEST_WORKFLOW = (
    "{lead}this workflow has no test run. Ask for one with workflows.request_test_run, read its "
    "result with runs.get, and ask to publish only after it succeeds."
)
_NO_TEST_AGENT = (
    "{lead}this agent has no test run. Ask for one with agents.request_test_run and read its "
    "result with runs.get. "
)
_NO_TEST = {
    "agent": {step: _NO_TEST_AGENT + then for step, then in _NOT_ENDED_NEXT.items()},
    "workflow": dict.fromkeys(_NOT_ENDED_NEXT, _NO_TEST_WORKFLOW),
}
_NOT_REACHED = (
    "{lead}the latest test run of this draft is not among its newest "
    f"{TEST_PAGES * TEST_PAGE_ROWS} runs, so its result could not be read. Ask for a test run, "
    "read its result with runs.get, and ask to publish only after it succeeds."
)
_LEADS = {
    "ask": "No publish card was created: ",
    "confirm": "Nothing was published, and the approval is still unused: ",
}


#: The modes that build a workflow: an agent made in one is a step of it, and has to be published
#: before the workflow's test, which M08 requires, can run it.
_WORKFLOW_MODES = frozenset({"build_workflow", "change_workflow"})


def needs_a_test(mode: str | None) -> bool:
    """Whether an agent with no test run at all may not be published in a conversation of ``mode``
    (OpenAgenticFramework#68): the first real run would be its test. Every mode but a workflow's,
    so a mode this release does not know, or none, asks for the test rather than skipping it."""
    return mode not in _WORKFLOW_MODES


def test_refusal(
    test: dict[str, Any] | None, *, kind: str, required: bool, step: str
) -> str | None:
    """Why a publish may not be asked for (``step`` ``ask``) or made (``confirm``) with ``test``
    the latest test of the ``kind`` (``agent`` or ``workflow``) draft, or ``None``.
    ``required``: a draft with no test is refused. A workflow's always is (M08 publishes one only
    after a passing test), and so is an agent's, except a helper agent of a workflow build: it has
    to be published before the workflow that uses it can be tested, and that test runs it."""
    lead = _LEADS[step]
    if test is None:
        return _NO_TEST[kind][step].format(lead=lead) if required else None
    if test is NOT_REACHED:
        return _NOT_REACHED.format(lead=lead)
    status = test["status"]
    if status not in ENDED:
        return (_NOT_ENDED + _NOT_ENDED_NEXT[step]).format(
            lead=lead, run_id=test["run_id"], status=status
        )
    if status != "succeeded":
        return _NOT_SUCCEEDED[step].format(lead=lead, run_id=test["run_id"], status=status)
    return None


def card_line(test: dict[str, Any] | None) -> str:
    """The publish card's line about the test, from the platform's read only."""
    if test is None:
        return "Latest test run: none."
    ended = f", ended {test['ended_at']}" if "ended_at" in test else ""
    return f"Latest test run: {test['run_id']}, {test['status']}{ended}."
