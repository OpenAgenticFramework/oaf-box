# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A ``tool.call`` step that can never reach a site is refused when it is added, not in a test run.

Seen on a real build, 25 Dec 2026: an on-demand workflow read a feed with ``rss.read`` in a
``tool.call`` step, and its test failed with ``tool.host_not_allowed``. A step's box holds only the
routes of the step's own connection, never one to a site by its address.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_tools import Box
from tests.assistant_tools.test_workflow_tools import _sent_graph, _with_graph

CALL = {"slug": "tool.call", "version": 1}
FEED = {"url": "'https://example.com/feed.xml'"}


@pytest.fixture
def box() -> Box:
    return Box()


def _settings(tool_id: str, fields: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"tool": {"tool_id": tool_id, "schema_version": 1}, "args": {"fields": fields}, **more}


def _updates(box: Box) -> int:
    return sum(r.operation == "updateWorkflowDraft" for r in box.api.requests)


async def _add(box: Box, wf: str, settings: dict[str, Any], kind: dict[str, Any] = CALL) -> Any:
    return await box.run(
        "workflows.add_node",
        workflow_id=wf,
        node_id="fetch",
        kind=kind,
        mode="all_items",
        settings=settings,
    )


@pytest.mark.parametrize(
    "settings",
    [
        _settings("rss.read", FEED),
        _settings("web.fetch", FEED),
        _settings("rss.read", FEED, connection_id="conn_1"),  # it takes no connection's route
        _settings("rss.read", {}),
        _settings("http.get", FEED),
        _settings("http.request", FEED, connection_id="conn_1"),  # a url never uses it
    ],
)
async def test_a_step_that_reaches_no_site_is_refused_with_what_to_use(
    box: Box, settings: dict[str, Any]
) -> None:
    result = await _add(box, _with_graph(box), settings)
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert settings["tool"]["tool_id"] in result.error.message
    assert "agent.published" in result.error.message and "allowed_hosts" in result.error.message
    assert "trigger.watcher" in result.error.message
    http = settings["tool"]["tool_id"].startswith("http.")
    assert ("connection_id and a path" in result.error.message) is http
    assert _updates(box) == 0


@pytest.mark.parametrize(
    "settings",
    [
        _settings("http.request", {"path": "'/hooks/team'"}, connection_id="conn_1"),
        _settings("http.get", {"path": "'/v1/items'"}),  # its connection may be chosen later
        _settings("acme.read", FEED, connection_id="conn_1"),
    ],
)
async def test_a_step_that_may_reach_its_site_is_added(box: Box, settings: dict[str, Any]) -> None:
    result = await _add(box, _with_graph(box), settings)
    assert result.error is None
    assert _sent_graph(box)["nodes"][-1]["settings"] == settings


@pytest.mark.parametrize(
    "settings",
    [{}, {"tool": None}, {"tool": {"tool_id": ["rss.read"]}}, {"tool": {"tool_id": {}}, "args": 1}],
)
async def test_settings_of_another_shape_are_left_to_the_api(
    box: Box, settings: dict[str, Any]
) -> None:
    result = await _add(box, _with_graph(box), settings)
    assert result.error is None
    assert _updates(box) == 1


async def test_a_url_set_on_an_http_step_is_refused(box: Box) -> None:
    wf = _with_graph(box)
    await _add(box, wf, _settings("http.get", {"path": "'/v1/items'"}, connection_id="conn_1"))
    before = _updates(box)
    refused = await box.run(
        "workflows.set_mapping", workflow_id=wf, node_id="fetch", setting="args", value=FEED
    )
    assert refused.error is not None and refused.error.code == "tool.input_invalid"
    assert "http.get" in refused.error.message
    assert _updates(box) == before
    taken = await box.run(
        "workflows.set_mapping",
        workflow_id=wf,
        node_id="fetch",
        setting="args",
        value={"path": "'/v2/items'"},
    )
    assert taken.error is None


async def test_a_draft_that_already_has_such_a_step_can_still_be_changed(box: Box) -> None:
    """The step may have been put there by hand, and removing it is the repair."""
    wf = _with_graph(box)
    graph = box.api.workflows[wf]["graph"]
    bad = {
        "id": "bad",
        "kind": CALL,
        "mode": "all_items",
        "settings": _settings("rss.read", FEED),
        "position": {"x": 0, "y": 240},
    }
    box.api.bump_workflow(wf, graph={**graph, "nodes": [*graph["nodes"], bad]})
    set_kind = {"slug": "data.set", "version": 1}
    assert (await _add(box, wf, {}, set_kind)).error is None
    assert (await box.run("workflows.remove_node", workflow_id=wf, node_id="bad")).error is None
    assert [n["id"] for n in _sent_graph(box)["nodes"]] == ["start", "shape", "fetch"]


HOOK = {"slug": "output.webhook", "version": 1}


@pytest.mark.parametrize(
    "settings",
    [
        {"url": "https://hooks.example.com/in"},
        {"url": "https://hooks.example.com/in", "connection_id": "conn_1", "path": "/in"},
    ],
)
async def test_a_webhook_step_given_a_url_is_refused_with_what_to_use(
    box: Box, settings: dict[str, Any]
) -> None:
    """oaf-api#17: the step posts to a path under a connection; a site by its address has no way
    out. The control is the same step with the path alone."""
    wf = _with_graph(box)
    result = await _add(box, wf, settings, HOOK)
    assert result.error is not None and result.error.code == "tool.input_invalid"
    for word in ("connection_id", "path", "post-from-an-unattended-workflow"):
        assert word in result.error.message
    assert _updates(box) == 0
    taken = await _add(box, wf, {"connection_id": "conn_1", "path": "/in"}, HOOK)
    assert taken.error is None and _updates(box) == 1


async def test_an_old_webhook_step_is_repaired_by_setting_its_connection_and_path(box: Box) -> None:
    """A draft saved when the step took a ``url``. No tool removes a setting, so writing either of
    the two drops it; the other settings stay."""
    wf = _with_graph(box)
    graph = box.api.workflows[wf]["graph"]
    old = {
        "id": "hook",
        "kind": HOOK,
        "mode": "per_item",
        "settings": {"url": "https://hooks.example.com/in", "body": {"fields": {"n": "item.n"}}},
        "position": {"x": 0, "y": 240},
    }
    box.api.bump_workflow(wf, graph={**graph, "nodes": [*graph["nodes"], old]})
    for setting, value in (
        ("path", "/in"),
        ("connection_id", "conn_1"),
        ("body", {"text": "item.t"}),
    ):
        result = await box.run(
            "workflows.set_mapping", workflow_id=wf, node_id="hook", setting=setting, value=value
        )
        assert result.error is None, setting
    [hook] = [n for n in _sent_graph(box)["nodes"] if n["id"] == "hook"]
    assert hook["settings"] == {
        "path": "/in",
        "connection_id": "conn_1",
        "body": {"fields": {"text": "item.t"}},
    }


async def test_only_a_webhook_step_loses_a_url_that_way(box: Box) -> None:
    wf = _with_graph(box)
    graph = box.api.workflows[wf]["graph"]
    other = {
        "id": "keep",
        "kind": {"slug": "data.set", "version": 1},
        "mode": "per_item",
        "settings": {"url": "x"},
        "position": {"x": 0, "y": 240},
    }
    box.api.bump_workflow(wf, graph={**graph, "nodes": [*graph["nodes"], other]})
    await box.run(
        "workflows.set_mapping", workflow_id=wf, node_id="keep", setting="path", value="/in"
    )
    [kept] = [n for n in _sent_graph(box)["nodes"] if n["id"] == "keep"]
    assert kept["settings"] == {"url": "x", "path": "/in"}
