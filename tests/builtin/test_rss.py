# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``rss.read``: RSS 2.0 and Atom, newest items, no DTD."""

from tests.builtin.broker import Answer
from tests.builtin.conftest import Box
from tests.builtin.upstream import FEEDS


async def test_an_rss_feed_is_read_and_cut_at_max_items(box: Box) -> None:
    result = await box.call("rss.read", {"url": "https://feeds.example.org/news.xml"})
    assert result.output is not None, result.error
    assert result.output["title"] == "Example News"
    assert [i["title"] for i in result.output["items"]] == ["First", "Second"]
    one = await box.call("rss.read", {"url": "https://feeds.example.org/news.xml", "max_items": 1})
    assert one.output is not None and one.output["truncated"] is True
    assert len(one.output["items"]) == 1


async def test_an_atom_feed_is_read(box: Box) -> None:
    result = await box.call("rss.read", {"url": "https://feeds.example.org/atom.xml"})
    assert result.output is not None
    assert result.output["items"][0]["link"] == "https://feeds.example.org/a/1"


async def test_a_feed_declaring_an_entity_is_refused(box: Box) -> None:
    laughs = (
        '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaaaaaa"><!ENTITY b "&a;&a;&a;">]>'
        "<rss><channel><title>&b;</title></channel></rss>"
    )
    box.broker.route(FEEDS, [Answer("GET", "/bad.xml", body=laughs)])
    result = await box.call("rss.read", {"url": "https://feeds.example.org/bad.xml"})
    assert result.error is not None and result.error.code == "tool.output_invalid"


async def test_a_refused_feed_is_a_failed_call_naming_host_and_status(box: Box) -> None:
    """A feed host that refuses (403) or is down (502) fails the call; it never reads as a feed
    with no items."""
    box.broker.route(
        FEEDS,
        [
            Answer("GET", "/refused.xml", status=403, body="<html>Forbidden</html>"),
            Answer("GET", "/down.xml", status=502, body="<html>Bad gateway</html>"),
        ],
    )
    for path, status in (("/refused.xml", 403), ("/down.xml", 502)):
        result = await box.call("rss.read", {"url": f"https://feeds.example.org{path}"})
        assert result.output is None
        assert result.error is not None and result.error.code == "platform.unavailable"
        assert (
            result.error.message == f"could not read the feed on feeds.example.org (HTTP {status})"
        )


async def test_a_broker_refusal_keeps_its_code_and_names_the_host(box: Box) -> None:
    unreachable = {"error": {"code": "broker.upstream_unreachable"}}
    box.broker.route(FEEDS, [Answer("GET", "/gone.xml", status=502, body=unreachable)])
    result = await box.call("rss.read", {"url": "https://feeds.example.org/gone.xml"})
    assert result.error is not None and result.error.code == "broker.upstream_unreachable"
    assert result.error.message == (
        "could not read the feed on feeds.example.org: broker.upstream_unreachable (HTTP 502)"
    )
