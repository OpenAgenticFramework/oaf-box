# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The client's ``listRunOperations`` page (oaf-box#49).

A resumed box knows only the item indexes its own ``oaf.write`` markers name, and a marker is
written after ``beginOperation`` returns the key. A box that died in that window left an index its
successor cannot see and will collide with -- the phase 3 agents blocker (oaf-engines#42). This call
is how it sees them.

Everything here is fail-closed, because the caller takes its next item index past what the call
returns: a page it wrongly reads as the last one puts it back on a taken index with nothing looking
wrong, and the effect happens twice.
"""

from typing import Any

import httpx
import pytest

from oaf_box.agent.client import BoxClient, Unreachable, args_digest
from tests.executor.conftest import WRITE, Lab, assignment

pytestmark = pytest.mark.anyio


async def _plant(lab: Lab, client: BoxClient, items: list[int]) -> None:
    """One ledger row per item index, through the real contract.

    ``approval_off`` so the run does not park on an approval: what is under test is the listing,
    not the gate. The step is a live one, because M9 gates a workflow's call by its own node
    (oaf-kernel#321).
    """
    step_id = await _live_step(lab, client)
    for item in items:
        await client.begin_operation(step_id, item, WRITE, f"sha256:{item:064d}")


async def _live_step(lab: Lab, client: BoxClient) -> str:
    """The id of a step of this run handed out to ``client``, pinned to ``WRITE``."""
    lab.allow(WRITE, approval_off=True, reconcile=False)
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("tool.call", [{}], {"args": {}}, tool=WRITE)
    )
    step = await client.get_step_work("live-step")
    assert step is not None
    return step.step_id


async def test_a_page_carries_its_items_and_a_cursor_field(lab: Lab) -> None:
    client = lab.box()
    await _plant(lab, client, [0, 1, 2])

    page = await client.list_run_operations()

    assert {row["item_index"] for row in page["items"]} == {0, 1, 2}
    assert "next_cursor" in page, "a caller cannot tell whether to page on"


async def test_paging_reaches_every_item(lab: Lab) -> None:
    """One at a time to the end: the traversal a resumed box actually makes.

    ``limit=1`` on purpose. With the default limit every planted row fits on one page, nothing is
    ever paged, and a client that ignored the cursor entirely would pass -- which is exactly what
    this test did before a planted fault showed it.
    """
    client = lab.box()
    planted = [0, 1, 2, 3]
    await _plant(lab, client, planted)

    seen: set[int] = set()
    cursor: Any = None
    pages = 0
    for _ in range(len(planted) + 2):  # bounded: a wrong cursor must not loop for ever
        page = await client.list_run_operations(cursor, limit=1)
        pages += 1
        seen.update(row["item_index"] for row in page["items"])
        cursor = page.get("next_cursor")
        if cursor is None:
            break

    assert cursor is None, "paging did not finish within the expected number of pages"
    assert seen == set(planted)
    assert pages > 1, "every row came back on one page, so nothing exercised the cursor"


async def test_an_index_a_dead_box_left_is_in_the_page(lab: Lab) -> None:
    """**The case this call exists for.** The successor can see what it must not collide with."""
    first = lab.box()
    await _plant(lab, first, [5])

    second = lab.box(reclaim=True)
    page = await second.list_run_operations()

    assert 5 in {row["item_index"] for row in page["items"]}


async def test_an_answer_without_items_is_unreachable_not_an_empty_page(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "I could not read it" is not "there is nothing there".

    Here the two differ by a duplicated effect: an empty page read as the truth moves the next index
    nowhere, and the box proposes onto an index the ledger already holds.
    """
    client = lab.box()

    async def answers_nothing(*_args: Any, **_kwargs: Any) -> Any:
        return {"not_items": []}

    monkeypatch.setattr(client, "_api", answers_nothing)

    with pytest.raises(Unreachable):
        await client.list_run_operations()


async def _answering(client: BoxClient, monkeypatch: pytest.MonkeyPatch, page: Any) -> None:
    async def answer(*_args: Any, **_kwargs: Any) -> Any:
        return page

    monkeypatch.setattr(client, "_api", answer)


async def test_a_missing_next_cursor_is_not_read_as_the_last_page(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**The duplicated-write case.** Absence and an explicit ``null`` are different claims.

    One says "no more pages"; the other says nothing at all. A caller treating the second as the
    first stops paging early, takes its next index past a short list, and proposes onto an index the
    ledger already holds.
    """
    client = lab.box()
    await _answering(client, monkeypatch, {"items": [{"item_index": 0}]})

    with pytest.raises(Unreachable):
        await client.list_run_operations()

    # An explicit null is a real answer and is accepted.
    await _answering(client, monkeypatch, {"items": [{"item_index": 0}], "next_cursor": None})
    page = await client.list_run_operations()
    assert page["next_cursor"] is None


async def test_a_row_without_an_item_index_raises(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validated here, not by the caller: skipping such a row quietly misses a taken index."""
    client = lab.box()
    for rows in ([{"state": "intended"}], ["not even an object"], [{"item_index": "0"}]):
        await _answering(client, monkeypatch, {"items": rows, "next_cursor": None})
        with pytest.raises(Unreachable):
            await client.list_run_operations()


async def test_an_empty_page_with_a_cursor_is_not_the_end(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Page length is never evidence of completion: the cursor is."""
    client = lab.box()
    await _answering(client, monkeypatch, {"items": [], "next_cursor": "more"})

    page = await client.list_run_operations()

    assert page["items"] == [] and page["next_cursor"] == "more"


async def test_a_limit_that_cannot_page_is_refused(lab: Lab) -> None:
    """A zero or negative limit is a caller error, not something to send and hope about."""
    client = lab.box()
    for bad in (0, -1):
        with pytest.raises(ValueError):
            await client.list_run_operations(limit=bad)


async def test_states_go_on_the_wire_repeated_not_comma_joined(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**The control that would have caught oaf-box#51**, and the reason it is written this way.

    The door declares ``states: Annotated[list[LedgerState] | None, Query()]``, so the filter is
    repeated -- ``?states=intended&states=outcome_unknown``. An earlier version of the client joined
    them with a comma, which is one value and not a valid state, and the door answers 422.

    Every other test here round-trips through ``tests/fake_api``, which I also wrote -- and it
    split on that comma, so the pair agreed with each other and with nothing else. **A test built
    from my assumption cannot disprove it.** So this one asserts the query string actually sent and
    never reaches the fake at all.
    """
    client = lab.box()
    seen: dict[str, Any] = {}

    async def capture(method: str, path: str, **kwargs: Any) -> Any:
        seen["params"] = kwargs.get("params")
        return {"items": [], "next_cursor": None}

    monkeypatch.setattr(client, "_api", capture)
    await client.list_run_operations(states=["outcome_unknown", "intended"])

    sent = httpx.QueryParams(seen["params"])
    assert sent.get_list("states") == ["intended", "outcome_unknown"], str(sent)
    assert "," not in str(sent), f"the filter was joined into one value: {sent}"


async def test_states_is_a_collection_not_a_string(lab: Lab) -> None:
    """A set-valued filter takes a set. An empty one is refused rather than meaning "everything"."""
    client = lab.box()
    await _plant(lab, client, [0])

    page = await client.list_run_operations(states=["intended", "outcome_unknown"])
    assert [row["item_index"] for row in page["items"]] == [0]

    with pytest.raises(ValueError):
        await client.list_run_operations(states=[])


async def test_the_executor_sends_the_call_with_its_intent(lab: Lab) -> None:
    """**The executor path, asserted on the request M9 receives** (oaf-orchestrator#135).

    A first version of this change added `proposed_call` to the client's signature with a default
    and tested it by calling the client directly. Every production caller still passed four
    arguments, so the field was omitted exactly as before and the tests were green -- a capability
    nothing reached. This drives `ToolCalls.run(...)`, which is the path an agent's write/act call
    actually takes, and reads the body off the recorded request.
    """
    import json
    from dataclasses import dataclass, field

    from oaf_kernel.contracts.m05_tools import ToolResult

    from oaf_box.executor.tools import StepTools

    @dataclass
    class _Runner:
        descriptors: list[object] = field(default_factory=list)

    client = lab.box()
    step_id = await _live_step(lab, client)
    args = {"path": "A.md", "text": "hello"}
    tools = StepTools(
        client=client,
        runner=_Runner(),  # type: ignore[arg-type]
        step_id=step_id,
        timeout_s=5.0,
        emit=lambda *a, **k: None,  # type: ignore[arg-type,misc]
    )

    async def _perform(key: str) -> ToolResult:
        return ToolResult(output={"ok": True}, untrusted=False)

    await tools.ledgered(WRITE, args, 0, _perform, None)

    bodies = [
        json.loads(r.content)
        for r in lab.api.requests
        if r.method == "POST" and r.url.path.endswith("/operations")
    ]
    assert bodies, "no beginOperation request was made"
    sent = bodies[-1]
    assert sent.get("proposed_call") is not None, "the executor still sends only the digest"
    assert sent["proposed_call"]["input"] == args
    # The pin's schema_version, never a constant: M9 and the engine both compare it, and the digest
    # is over the arguments only so it cannot tell two versions of one call apart.
    assert sent["proposed_call"]["schema_version"] == WRITE.schema_version
    assert sent["args_digest"] == args_digest(args)
