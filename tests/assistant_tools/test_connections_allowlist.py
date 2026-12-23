# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``connections.list`` answers only fields it names, at every level (oaf-box#122).

Before, the run credential's ``may_assign`` was dropped from each connection but kept on the object
around them, and a body whose ``items`` was not a list was handed to the model verbatim. Now the
whole answer is rebuilt from an allowlist: the page (``items``, ``next_cursor``), each connection or
connection kind, and the objects inside a connection (``settings``, ``limits``). A body this tool
does not recognise is refused with ``tool.output_invalid``, as a body that is not an object is.
"""

import json
from typing import Any

import pytest

from oaf_box.assistant_tools import connections
from tests.assistant_tools.test_tools import SOURCE, Box

CONN = "conn_" + "a" * 32
PLANTED = "sk-live-planted-envelope-value"


@pytest.fixture
def box() -> Box:
    return Box()


def _connection(**extra: Any) -> dict[str, Any]:
    """A connection as M05's ``Connection`` schema answers it, plus ``extra``."""
    return {
        "id": CONN,
        "name": "Credits",
        "kind": "http_bearer",
        "status": "ok",
        "settings": {"base_url": "https://api.example.com", "repository": None},
        "secret_hosts": ["api.example.com"],
        "enters_box": False,
        "last_tested_at": None,
        "last_used_at": None,
        "created_by": "usr_" + "1" * 32,
        "created_at": "2026-12-01T00:00:00Z",
        "assignment_required": True,
        "allows_imported_operations": False,
        "limits": [{"method": "GET", "path": "/v1/credits", "query_keys": []}],
        **extra,
    }


def _kind(**extra: Any) -> dict[str, Any]:
    return {
        "kind": "http_bearer",
        "auth_method": "api_key",
        "secret_fields": ["token"],
        "settings": ["base_url"],
        "secret_hosts": [],
        "hosts_from": ["base_url"],
        "delivery": "brokered",
        "mintable": False,
        "can_enter_box": False,
        "setup_needed": [],
        **extra,
    }


async def test_the_envelope_keeps_no_may_assign_and_no_unknown_field(box: Box) -> None:
    """Row A of the ticket, and an unrecognised field planted beside it."""
    box.api.connection_body = {
        "items": [_connection(may_assign=False)],
        "next_cursor": None,
        "may_assign": False,
        "secret_token": PLANTED,
    }
    listed = await box.run("connections.list")
    assert listed.error is None, listed.error
    dumped = json.dumps(listed.output)
    assert "may_assign" not in dumped
    assert PLANTED not in dumped and "secret_token" not in dumped
    assert set(listed.output) == {"items", "next_cursor"}


async def test_a_body_whose_items_is_not_a_list_is_refused_not_forwarded(box: Box) -> None:
    """Row B of the ticket: before, this body reached the model verbatim."""
    box.api.connection_body = {"items": None, "may_assign": False, "secret_token": PLANTED}
    listed = await box.run("connections.list")
    assert listed.error is not None and listed.error.code == "tool.output_invalid"
    assert PLANTED not in json.dumps([listed.output, listed.error.message])


async def test_an_item_that_is_not_an_object_is_refused(box: Box) -> None:
    box.api.connection_body = {"items": [PLANTED], "next_cursor": None}
    listed = await box.run("connections.list")
    assert listed.error is not None and listed.error.code == "tool.output_invalid"
    assert PLANTED not in json.dumps([listed.output, listed.error.message])


async def test_unknown_fields_are_dropped_inside_a_connection_too(box: Box) -> None:
    item = _connection(may_assign=True, token=PLANTED)
    item["settings"] = {**item["settings"], "may_assign": True, "password": PLANTED}
    item["limits"] = [{**item["limits"][0], "secret": PLANTED}]
    box.api.connection_body = {"items": [item], "next_cursor": None}
    listed = await box.run("connections.list")
    assert listed.error is None, listed.error
    dumped = json.dumps(listed.output)
    assert "may_assign" not in dumped and PLANTED not in dumped


async def test_a_value_of_the_wrong_shape_under_a_known_name_is_dropped(box: Box) -> None:
    """A known leaf name carrying an object is not a value this tool recognises."""
    box.api.connection_body = {
        "items": [_connection(name={"may_assign": False, "x": PLANTED})],
        "next_cursor": {"nested": PLANTED},
    }
    listed = await box.run("connections.list")
    assert listed.error is None, listed.error
    dumped = json.dumps(listed.output)
    assert "may_assign" not in dumped and PLANTED not in dumped
    assert "name" not in listed.output["items"][0]


async def test_the_control_keeps_every_named_field_and_adds_who_may_use(box: Box) -> None:
    """A fix that filters everything fails here: the page, the cursor, every connection field
    M05 answers, and ``who_may_use`` survive."""
    box.api.connection_body = {"items": [_connection()], "next_cursor": "c2"}
    listed = await box.run("connections.list")
    assert listed.error is None, listed.error
    assert listed.output == {
        "items": [{**_connection(), "who_may_use": connections.WHO_MAY_USE}],
        "next_cursor": "c2",
    }


async def test_the_kinds_list_goes_through_the_same_allowlist(box: Box) -> None:
    box.api.connection_kinds_body = {
        "items": [_kind(), _kind(kind="gmail", may_assign=False, note=PLANTED)],
        "next_cursor": None,
        "may_assign": False,
    }
    listed = await box.run("connections.list", kinds=True)
    assert listed.error is None, listed.error
    assert listed.output == {"items": [_kind(), _kind(kind="gmail")], "next_cursor": None}


def _tool() -> dict[str, Any]:
    manifest = json.loads((SOURCE / "oaf-extension.json").read_text())
    tool: dict[str, Any] = next(t for t in manifest["tools"] if t["name"] == "connections.list")
    return tool


def test_the_output_schema_is_the_handlers_own_allowlist() -> None:
    """The manifest declares exactly the fragments the handler keeps by, so neither can widen
    without the other; and no leaf is an empty schema: every one states its type."""
    tool = _tool()
    assert tool["schema_version"] == 3
    assert tool["output_schema"] == connections.OUTPUT_SCHEMA
    assert "may_assign" not in json.dumps(tool["output_schema"])

    def leaves(node: Any) -> list[Any]:
        if isinstance(node, dict) and "anyOf" in node:
            return [leaf for branch in node["anyOf"] for leaf in leaves(branch)]
        if node.get("type") == "object":
            return [leaf for v in node["properties"].values() for leaf in leaves(v)]
        if node.get("type") == "array":
            return leaves(node["items"])
        return [node]

    found = leaves(tool["output_schema"])
    assert found and all("type" in leaf for leaf in found), [f for f in found if "type" not in f]


async def test_a_value_of_the_wrong_type_or_shape_is_dropped(box: Box) -> None:
    """``"true"`` is not a boolean, an id must have the id shape, a status must be one M05
    states; each is dropped, and the rest of the connection is kept."""
    item = _connection(
        assignment_required="true",
        enters_box=1,
        id="conn_" + PLANTED,
        status="admin",
        created_by=PLANTED,
        secret_hosts=["api.example.com", 3],
    )
    box.api.connection_body = {"items": [item], "next_cursor": None}
    listed = await box.run("connections.list")
    assert listed.error is None, listed.error
    (kept,) = listed.output["items"]
    for name in ("assignment_required", "enters_box", "id", "status", "created_by", "secret_hosts"):
        assert name not in kept, name
    assert "who_may_use" not in kept  # assignment_required "true" is not true
    assert kept["name"] == "Credits" and kept["settings"]["base_url"] == "https://api.example.com"
    assert PLANTED not in json.dumps(listed.output)


async def test_a_kind_with_an_unknown_auth_method_or_setup_keeps_neither(box: Box) -> None:
    box.api.connection_kinds_body = {
        "items": [_kind(auth_method="magic", setup_needed=["oauth_app", "root"], mintable="no")],
        "next_cursor": 7,
    }
    listed = await box.run("connections.list", kinds=True)
    assert listed.error is None, listed.error
    (kept,) = listed.output["items"]
    assert {"auth_method", "setup_needed", "mintable"}.isdisjoint(kept)
    assert "next_cursor" not in listed.output


# ---------------------------------------------------------------- the handler on its own
#
# The executor checks a result against the declared output schema, so through ``box.run`` some
# malformed bodies are refused by that check before this tool's own guard matters. The ticket
# measured the handler itself; these do the same, so the guard is proven without the schema.


def _ctx(body: Any) -> Any:
    from oaf_box.assistant_tools._api import Answer, Ctx

    async def send(*_: Any) -> Answer:
        return Answer(body=body)

    return Ctx(send=send, run_id="run_1", conversation_id="cnv_1", mode="build_agent")


@pytest.mark.parametrize(
    "body",
    [
        {"items": None, "may_assign": False, "secret_token": PLANTED},
        {"may_assign": False, "secret_token": PLANTED},
        {"items": "x", "secret_token": PLANTED},
        {"items": [PLANTED], "next_cursor": None},
    ],
    ids=["items-null", "items-missing", "items-a-string", "item-not-an-object"],
)
async def test_the_handler_refuses_a_body_it_does_not_recognise(body: Any) -> None:
    with pytest.raises(connections.Failure) as refused:
        await connections.list_connections(_ctx(body), {})
    assert refused.value.code == "tool.output_invalid"
    assert PLANTED not in str(refused.value)


async def test_the_handler_rebuilds_the_envelope_from_the_allowlist() -> None:
    body = {"items": [_connection(may_assign=False)], "may_assign": False, "x": PLANTED}
    out = await connections.list_connections(_ctx(body), {})
    assert "may_assign" not in json.dumps(out) and PLANTED not in json.dumps(out)
    assert set(out) == {"items"}


async def test_a_who_may_use_the_api_sends_is_never_passed_on(box: Box) -> None:
    """``who_may_use`` is this tool's own text: one planted by the API on an unrestricted
    connection is dropped, and on a restricted one it is replaced, never kept."""
    box.api.connection_body = {
        "items": [
            _connection(assignment_required=False, who_may_use=PLANTED),
            _connection(who_may_use=PLANTED),
        ],
        "next_cursor": None,
    }
    listed = await box.run("connections.list")
    assert listed.error is None, listed.error
    first, second = listed.output["items"]
    assert "who_may_use" not in first
    assert second["who_may_use"] == connections.WHO_MAY_USE
    assert PLANTED not in json.dumps(listed.output)
