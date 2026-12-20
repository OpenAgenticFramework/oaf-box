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
    env = box.runner._route_env(box.runner._tools[("web.fetch", 2)])
    assert env and all(name.startswith("OAF_ROUTE_FREE_") for name in env)


async def test_an_http_error_page_is_a_failed_call_naming_host_and_status(box: Box) -> None:
    """A site that refuses (4xx) or is down (5xx) fails the call: its error page is not the page
    the agent asked for, and read as text it let an agent answer as if it had read the site. The
    code says which (OpenAgenticFramework#55): a missing page, a refused one, or a site that is
    down."""
    cases = (
        ("/gone", 404, "tool.page_not_found", "the page was not found "),
        ("/removed", 410, "tool.page_not_found", "the page was not found "),
        ("/refused", 403, "tool.page_refused", "the site refused the request "),
        ("/slow-down", 429, "tool.page_refused", "the site refused the request "),
        ("/bad", 400, "tool.page_refused", "the site refused the request "),
        ("/down", 502, "platform.unavailable", ""),
        ("/broken", 500, "platform.unavailable", ""),
    )
    box.broker.route(
        SITE,
        [Answer("GET", p, status=s, body="<html><p>Error page</p></html>") for p, s, _, _ in cases],
    )
    for path, status, code, said in cases:
        result = await box.call("web.fetch", {"url": f"https://example.com{path}"})
        assert result.output is None
        assert result.error is not None and result.error.code == code, (path, result.error)
        where = f"could not read example.com: {said}" if said else "could not read example.com "
        assert result.error.message == f"{where}(HTTP {status})"


async def test_a_broker_refusal_keeps_its_code_and_names_the_host(box: Box) -> None:
    refused = {"error": {"code": "broker.upstream_refused"}}
    box.broker.route(SITE, [Answer("GET", "/private", status=403, body=refused)])
    result = await box.call("web.fetch", {"url": "https://example.com/private"})
    assert result.error is not None and result.error.code == "broker.upstream_refused"
    assert result.error.message == (
        "could not read example.com: broker.upstream_refused (HTTP 403)"
    )


_HTML = {"Content-Type": "text/html"}


async def test_a_page_returns_its_links(box: Box) -> None:
    """Its links come back as full URLs, http(s) only, and its text is what it always was."""
    page = '<a href="/item?id=1">One</a><a href="mailto:x@y.z">M</a>'
    box.broker.route(SITE, [Answer("GET", "/list", body=page, headers=_HTML)])
    result = await box.call("web.fetch", {"url": "https://example.com/list"})
    assert result.output is not None, result.error
    assert result.output["links"] == [{"text": "One", "url": "https://example.com/item?id=1"}]
    assert result.output["text"] == "OneM"
    assert result.output["truncated"] is False


async def test_a_json_answer_has_no_links(box: Box) -> None:
    body = {"see": "https://example.com/elsewhere"}
    box.broker.route(
        SITE, [Answer("GET", "/api", body=body, headers={"Content-Type": "application/json"})]
    )
    result = await box.call("web.fetch", {"url": "https://example.com/api"})
    assert result.output is not None, result.error
    assert result.output["links"] == []


async def test_too_many_links_mark_the_page_truncated(box: Box) -> None:
    """More than 500 links: the first 500 come back and the page says it was cut, while its text,
    which was not cut, carries no note."""
    page = "".join(f'<a href="/p/{i}">{i}</a>' for i in range(600))
    box.broker.route(SITE, [Answer("GET", "/many", body=page, headers=_HTML)])
    result = await box.call("web.fetch", {"url": "https://example.com/many"})
    assert result.output is not None, result.error
    assert len(result.output["links"]) == 500 and result.output["truncated"] is True
    assert "[truncated:" not in result.output["text"]
