# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The web API tools (OpenAgenticFramework#598, part B): ``tools.find``'s catalogue step,
``apis.describe`` and ``apis.request_add`` (M15 *Amendments (2026-11-27)* rules 1 to 5)."""

from typing import Any

import pytest

from oaf_box.assistant_tools._api import STEPS
from oaf_box.assistant_tools.executor import _owns
from tests.assistant_tools.fake import RUN_ID
from tests.assistant_tools.test_tools import Box

STARS = {"slug": "github", "operations": ["repos/list-for-org"], "settings_revision": 1}


@pytest.fixture
def box() -> Box:
    made = Box()
    made.api.add_catalogue_entry()
    return made


def _output(result: Any) -> dict[str, Any]:
    assert result.error is None, result.error
    assert isinstance(result.output, dict)
    return result.output


# ---------------------------------------------------------------- tools.find


async def test_tools_find_asks_for_general_tools_and_searches_the_catalogue_in_one_call(
    box: Box,
) -> None:
    found = _output(await box.run("tools.find", q="github stars"))
    assert box.api.operations() == ["listTools", "listApiCatalogue"]
    catalogue = box.api.requests[1]
    assert [line["tool_id"] for line in box.lines()] == ["tools.find", "tools.find.catalogue"]
    started = [line["input"]["query"] for line in box.lines("started")]
    assert started == [{"q": "github stars", "with_general": "true"}, {"q": "github stars"}]
    assert catalogue.operation == "listApiCatalogue"
    [entry] = found["catalogue"]
    assert entry["slug"] == "github"
    assert entry["settings_revision"] == 1
    assert entry["addable_public"] == ["repos/list-for-org"]
    assert "catalogue_unavailable" not in found


async def test_tools_find_leaves_out_entries_with_nothing_to_add_and_turned_off_ones(
    box: Box,
) -> None:
    box.api.add_catalogue_entry("full", addable_public=[], addable_with_connection=[])
    box.api.add_catalogue_entry("off", enabled=False)
    box.api.add_catalogue_entry("partly", addable_public=[], imports=[{"usable": True}])
    found = _output(await box.run("tools.find"))
    assert [e["slug"] for e in found["catalogue"]] == ["github", "partly"]


async def test_a_refused_catalogue_step_still_answers_the_tools_and_says_so(box: Box) -> None:
    """Before the kernel lists ``listApiCatalogue`` in a run's ``allowed_operations``, the step
    is refused. The tools are still answered, and the refusal is named: *could not search the
    catalogue* is never shown as *the catalogue has nothing*."""
    box.api.fail_next("listApiCatalogue", "auth.forbidden")
    found = _output(await box.run("tools.find", q="mail"))
    assert found["items"] == [{"description": "outside text"}]
    assert found["catalogue_unavailable"] == "auth.forbidden"
    assert "catalogue" not in found


async def test_a_later_page_of_tools_does_not_search_the_catalogue_again(box: Box) -> None:
    found = _output(await box.run("tools.find", q="mail", cursor="c2"))
    assert box.api.operations() == ["listTools"]
    assert "catalogue" not in found and "catalogue_unavailable" not in found


# ---------------------------------------------------------------- apis.describe


async def test_apis_describe_reads_one_entry_and_is_marked_untrusted(box: Box) -> None:
    result = await box.run("apis.describe", slug="github")
    entry = _output(result)["entry"]
    assert [op["key"] for op in entry["operations"]] == ["repos/list-for-org", "issues/create"]
    assert result.untrusted
    assert box.api.operations() == ["getApiCatalogueEntry"]
    missing = await box.run("apis.describe", slug="nope")
    assert missing.error is not None and missing.error.code == "api_catalogue.not_found"


# ---------------------------------------------------------------- apis.request_add


async def test_request_add_creates_one_assistant_change_carrying_the_import(box: Box) -> None:
    agent = box.api.add_agent()
    first = _output(await box.run("apis.request_add", **STARS, for_target_id=agent))
    assert first["status"] == "waiting_for_approval"
    assert box.api.operations() == ["createPendingAction"]
    sent = box.api.requests[0].body
    assert sent["kind"] == "assistant_change" and sent["run_id"] == RUN_ID
    assert sent["confirms"] == {
        "operation_id": "importApiFromCatalogue",
        "target_kind": "api_catalogue_entry",
        "target_id": "github",
        "revision": 1,
    }
    # The fewest operations and no connection: only what the request named.
    assert sent["catalogue_import"] == {
        "operations": ["repos/list-for-org"],
        "for_target_id": agent,
    }
    assert "public data only" in sent["description"]
    assert box.api.imports == []


async def test_request_add_needs_the_settings_revision_on_its_first_call(box: Box) -> None:
    result = await box.run("apis.request_add", slug="github", operations=["repos/list-for-org"])
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert box.api.requests == []


async def test_request_add_imports_only_after_the_approval_and_only_once(box: Box) -> None:
    agent = box.api.add_agent()
    args = {**STARS, "for_target_id": agent}
    action_id = _output(await box.run("apis.request_add", **args))["action_id"]
    waiting = _output(await box.run("apis.request_add", **args, action_id=action_id))
    assert waiting == {"status": "waiting_for_approval", "action_id": action_id}
    assert box.api.imports == []
    box.api.answer(action_id, "approve")
    done = _output(await box.run("apis.request_add", **args, action_id=action_id))
    assert done["status"] == "done" and done["approved_by"] == "person"
    assert done["result"]["operations"] == ["repos/list-for-org"]
    slug, body = box.api.imports[0]
    assert slug == "github"
    assert body == {
        "operations": ["repos/list-for-org"],
        "for_target_id": agent,
        "approved_action_id": action_id,
    }
    # A retry after a lost answer is the same import, not a second one.
    again = _output(await box.run("apis.request_add", **args, action_id=action_id))
    assert again["result"] == done["result"]
    assert len(box.api.imports) == 1


async def test_request_add_for_another_target_or_more_operations_is_refused(box: Box) -> None:
    agent, other = box.api.add_agent(), box.api.add_agent("Other")
    action_id = _output(await box.run("apis.request_add", **STARS, for_target_id=agent))[
        "action_id"
    ]
    box.api.answer(action_id, "approve")
    moved = await box.run("apis.request_add", **STARS, for_target_id=other, action_id=action_id)
    assert moved.error is not None
    assert moved.error.code == "pending_action.changed_since_approval"
    wider = await box.run(
        "apis.request_add",
        **{**STARS, "operations": ["repos/list-for-org", "issues/create"]},
        for_target_id=agent,
        action_id=action_id,
    )
    assert wider.error is not None
    assert wider.error.code == "pending_action.changed_since_approval"
    assert box.api.imports == []


async def test_request_add_never_uses_an_action_for_another_entry_or_run(box: Box) -> None:
    box.api.add_catalogue_entry("stripe")
    action_id = _output(await box.run("apis.request_add", **STARS))["action_id"]
    box.api.answer(action_id, "approve")
    other = await box.run("apis.request_add", **{**STARS, "slug": "stripe"}, action_id=action_id)
    assert other.error is not None and other.error.code == "tool.input_invalid"
    box.api.actions[action_id]["created_by_run"] = "run_someone_else"
    stolen = await box.run("apis.request_add", **STARS, action_id=action_id)
    assert stolen.error is not None and stolen.error.code == "tool.input_invalid"
    assert box.api.imports == []


async def test_request_add_approved_at_creation_says_nobody_was_asked(box: Box) -> None:
    box.api.approve_at_creation = True
    first = _output(await box.run("apis.request_add", **STARS))
    assert first["status"] == "approved" and first["approved_by"] == "automatically"
    assert "Call this tool again now" in first["note"]
    done = _output(await box.run("apis.request_add", **STARS, action_id=first["action_id"]))
    assert done["status"] == "done" and done["approved_by"] == "automatically"


async def test_request_add_with_a_connection_names_it_on_the_card(box: Box) -> None:
    await box.run(
        "apis.request_add",
        **{**STARS, "operations": ["issues/create"]},
        connection_id="con_1",
    )
    sent = box.api.requests[0].body
    assert sent["catalogue_import"] == {"operations": ["issues/create"], "connection_id": "con_1"}
    assert "con_1" in sent["description"]


async def test_a_rejected_request_imports_nothing(box: Box) -> None:
    action_id = _output(await box.run("apis.request_add", **STARS))["action_id"]
    box.api.answer(action_id, "reject")
    answer = _output(await box.run("apis.request_add", **STARS, action_id=action_id))
    assert answer == {"status": "rejected"}
    assert "importApiFromCatalogue" not in box.api.operations()


async def test_the_api_tools_reach_only_their_own_steps_and_never_a_description_import() -> None:
    """Rule 5: no step reaches ``createOpenApiImport``; each API tool owns its own steps only."""
    assert "createOpenApiImport" not in STEPS.values()
    assert _owns("apis.request_add", "apis.request_add.confirmed")
    assert _owns("tools.find", "tools.find.catalogue")
    assert not _owns("apis.describe", "apis.request_add.confirmed")
    assert not _owns("apis.request_add", "agents.get")
