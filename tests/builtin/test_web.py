# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``web.fetch``: allowed hosts only, readable text out."""

from tests.builtin.broker import Answer
from tests.builtin.conftest import Box
from tests.builtin.upstream import SITE


async def test_a_page_comes_back_as_its_text(box: Box) -> None:
    result = await box.call("web.fetch", {"url": "https://example.com/"})
    assert result.output is not None, result.error
    assert result.output["title"] == "Example Domain"
    assert "This domain is for use in examples." in result.output["text"]
    assert "script text" not in result.output["text"] and "color" not in result.output["text"]
    assert result.untrusted is True and box.broker.seen[-1].route == SITE


async def test_web_fetch_without_allowed_host_has_no_route(box: Box) -> None:
    """A host the agent does not allow has no credential-free route: the tool fails before any
    request, and the HTTP **connection** route bound to it is never handed to it."""
    result = await box.call("web.fetch", {"url": "https://not-allowed.example.net/"})
    assert result.error is not None and result.error.code == "tool.host_not_allowed"
    assert not box.broker.seen
    env = box.runner._route_env(box.runner._tools[("web.fetch", 1)])
    assert env and all(name.startswith("OAF_ROUTE_FREE_") for name in env)


async def test_an_http_error_page_is_a_failed_call_naming_host_and_status(box: Box) -> None:
    """A site that refuses (403) or is down (502) fails the call: its error page is not the page
    the agent asked for, and read as text it let an agent answer as if it had read the site."""
    box.broker.route(
        SITE,
        [
            Answer("GET", "/refused", status=403, body="<html><p>Forbidden</p></html>"),
            Answer("GET", "/down", status=502, body="<html><p>Bad gateway</p></html>"),
        ],
    )
    for path, status in (("/refused", 403), ("/down", 502)):
        result = await box.call("web.fetch", {"url": f"https://example.com{path}"})
        assert result.output is None
        assert result.error is not None and result.error.code == "platform.unavailable"
        assert result.error.message == f"could not read example.com (HTTP {status})"


async def test_a_broker_refusal_keeps_its_code_and_names_the_host(box: Box) -> None:
    refused = {"error": {"code": "broker.upstream_refused"}}
    box.broker.route(SITE, [Answer("GET", "/private", status=403, body=refused)])
    result = await box.call("web.fetch", {"url": "https://example.com/private"})
    assert result.error is not None and result.error.code == "broker.upstream_refused"
    assert result.error.message == (
        "could not read example.com: broker.upstream_refused (HTTP 403)"
    )
