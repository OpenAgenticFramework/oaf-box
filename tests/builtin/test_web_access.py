# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""OpenAgenticFramework#55: under ``ask`` and ``any_public`` the web tools send a site the run has
not listed through the route ``free.*``, wait while the person is asked, and report a deny as
``tool.host_denied``; without that route an unlisted site is refused in the box, as before."""

from typing import Any

import pytest

from tests.builtin import upstream
from tests.builtin.broker import Answer
from tests.builtin.conftest import Box, MakeBox
from tests.builtin.upstream import SITE

WILDCARD = "free.*"
NEWS = "free.news.example.org"
WEB_TOOLS = ("web.fetch", "rss.read", "http.get", "http.request")
READ_TOOLS = ("web.fetch", "rss.read", "http.get")
_PAGE = Answer(
    "GET",
    "/story",
    body="<html><title>Story</title><p>Read me</p></html>",
    headers={"Content-Type": "text/html"},
)
_FEED = Answer(
    "GET",
    "/feed.xml",
    headers={"Content-Type": "application/rss+xml"},
    body=b"<rss><channel><title>News</title><item><title>One</title></item></channel></rss>",
)


@pytest.fixture
async def asking_box(make_box: MakeBox) -> Box:
    """A box given ``free.*``, bound to the four web tools as a run under ``ask`` binds it."""
    routes = {
        tool: [*names, WILDCARD] if tool in WEB_TOOLS else names
        for tool, names in upstream.TOOL_ROUTES.items()
    }
    box = await make_box(routes, (WILDCARD,))
    box.broker.route(NEWS, [_PAGE, _FEED, Answer("POST", "/hook", status=201, body={"ok": 1})])
    return box


def _call_for(tool: str) -> dict[str, Any]:
    if tool == "rss.read":
        return {"url": "https://news.example.org/feed.xml"}
    if tool == "http.request":
        return {"url": "https://news.example.org/hook", "method": "POST", "json": {"a": 1}}
    return {"url": "https://news.example.org/story"}


async def test_web_fetch_reaches_an_unlisted_site_through_the_wildcard(asking_box: Box) -> None:
    result = await asking_box.call("web.fetch", {"url": "https://news.example.org/story"})
    assert result.output is not None, result.error
    assert result.output["title"] == "Story"
    assert [(s.route, s.path) for s in asking_box.broker.seen] == [(NEWS, "/story")]


async def test_a_listed_site_keeps_its_own_route(asking_box: Box) -> None:
    result = await asking_box.call("web.fetch", {"url": "https://example.com/"})
    assert result.output is not None, result.error
    assert [s.route for s in asking_box.broker.seen] == [SITE]


async def test_a_host_is_asked_about_in_its_normal_form(asking_box: Box) -> None:
    result = await asking_box.call("web.fetch", {"url": "https://News.Example.ORG./story"})
    assert result.output is not None, result.error
    assert [s.route for s in asking_box.broker.seen] == [NEWS]


async def test_web_fetch_waits_while_the_person_is_asked(asking_box: Box) -> None:
    asking_box.broker.pending[NEWS] = 1
    result = await asking_box.call("web.fetch", {"url": "https://news.example.org/story"})
    assert result.output is not None, result.error
    assert [s.route for s in asking_box.broker.seen] == [NEWS, NEWS]


async def test_http_request_never_sends_to_a_site_the_run_has_not_listed(asking_box: Box) -> None:
    """The broker sends only ``GET`` on a credential-free route, so a write to a new site is
    refused in the box, as before, and nobody is asked about a request that could never go."""
    result = await asking_box.call("http.request", _call_for("http.request"))
    assert result.error is not None and result.error.code == "tool.host_not_allowed"
    assert not asking_box.broker.seen


@pytest.mark.parametrize("tool", READ_TOOLS)
async def test_a_denied_site_is_tool_host_denied(asking_box: Box, tool: str) -> None:
    asking_box.broker.denied.add(NEWS)
    result = await asking_box.call(tool, _call_for(tool))
    assert result.output is None
    assert result.error is not None and result.error.code == "tool.host_denied"
    assert result.error.message == "news.example.org was not allowed for this run"


async def test_a_redirect_to_a_new_site_asks_under_ask(asking_box: Box) -> None:
    asking_box.broker.route(
        SITE,
        [
            Answer(
                "GET", "/moved", status=302, headers={"Location": "https://news.example.org/story"}
            )
        ],
    )
    asking_box.broker.pending[NEWS] = 1
    result = await asking_box.call("web.fetch", {"url": "https://example.com/moved"})
    assert result.output is not None, result.error
    assert result.output["title"] == "Story"
    assert [s.route for s in asking_box.broker.seen] == [SITE, NEWS, NEWS]


async def test_a_redirect_to_a_denied_site_is_tool_host_denied(asking_box: Box) -> None:
    asking_box.broker.route(
        SITE,
        [
            Answer(
                "GET", "/moved", status=302, headers={"Location": "https://news.example.org/story"}
            )
        ],
    )
    asking_box.broker.denied.add(NEWS)
    result = await asking_box.call("web.fetch", {"url": "https://example.com/moved"})
    assert result.error is not None and result.error.code == "tool.host_denied"


async def test_a_redirect_to_a_new_site_is_refused_without_the_wildcard(box: Box) -> None:
    box.broker.route(
        SITE,
        [
            Answer(
                "GET", "/moved", status=302, headers={"Location": "https://news.example.org/story"}
            )
        ],
    )
    result = await box.call("web.fetch", {"url": "https://example.com/moved"})
    assert result.error is not None and result.error.code == "tool.redirect_refused"
    assert [s.route for s in box.broker.seen] == [SITE]


@pytest.mark.parametrize("tool", WEB_TOOLS)
async def test_without_the_wildcard_an_unlisted_site_is_refused_in_the_box(
    box: Box, tool: str
) -> None:
    result = await box.call(tool, _call_for(tool))
    assert result.error is not None and result.error.code == "tool.host_not_allowed"
    assert not box.broker.seen


async def test_without_the_wildcard_an_odd_spelling_is_refused_as_before(box: Box) -> None:
    result = await box.call("web.fetch", {"url": "https://Example.COM./"})
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert not box.broker.seen


async def test_a_tool_given_the_wildcard_waits_longer_than_one_without(asking_box: Box) -> None:
    runner = asking_box.runner
    given = runner._route_env(runner._tools[("web.fetch", 2)])
    assert "OAF_ROUTE_FREE__" in given
    assert runner._call_timeout(given) > runner._call_timeout({})


async def test_a_wait_is_not_cut_by_the_calls_own_timeout(asking_box: Box) -> None:
    """The longer timeout is applied where the tool's process is started: a call held two
    seconds by a person's answer outlives a one second ``timeout_s``."""
    asking_box.runner._timeout_s = 1.0
    asking_box.broker.pending[NEWS] = 1
    result = await asking_box.call("web.fetch", {"url": "https://news.example.org/story"})
    assert result.output is not None, result.error
