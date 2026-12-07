# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``web.fetch``: allowed hosts only, readable text out."""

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
