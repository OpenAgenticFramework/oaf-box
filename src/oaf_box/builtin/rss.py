# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``rss.read`` (read): the newest items of one RSS 2.0 or Atom feed on an allowed host.

Like ``web.fetch`` it reaches only the agent's allowed hosts, through their credential-free
routes. A feed that declares a DTD or an entity is refused before parsing, so no entity is ever
expanded (``tool.output_invalid``). A feed host that answers anything but 200 fails the call
(``platform.unavailable``), naming the host and the status, so the agent cannot take a refused
feed for an empty one. A refusal by the broker keeps its own code and names the host too.
"""

import xml.etree.ElementTree as ElementTree
from typing import Any

from ._route import Asking, Failure, free_route, split_url

MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_SUMMARY_CHARS = 2000
_ATOM = "{http://www.w3.org/2005/Atom}"


def _text(node: ElementTree.Element | None) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def _rss_items(channel: ElementTree.Element) -> list[dict[str, str]]:
    return [
        {
            "title": _text(item.find("title")),
            "link": _text(item.find("link")),
            "published": _text(item.find("pubDate")),
            "summary": _text(item.find("description"))[:MAX_SUMMARY_CHARS],
        }
        for item in channel.findall("item")
    ]


def _atom_items(feed: ElementTree.Element) -> list[dict[str, str]]:
    items = []
    for entry in feed.findall(f"{_ATOM}entry"):
        link = entry.find(f"{_ATOM}link")
        summary = _text(entry.find(f"{_ATOM}summary")) or _text(entry.find(f"{_ATOM}content"))
        items.append(
            {
                "title": _text(entry.find(f"{_ATOM}title")),
                "link": link.get("href", "") if link is not None else "",
                "published": _text(entry.find(f"{_ATOM}updated"))
                or _text(entry.find(f"{_ATOM}published")),
                "summary": summary[:MAX_SUMMARY_CHARS],
            }
        )
    return items


def parse_feed(raw: bytes) -> tuple[str, list[dict[str, str]]]:
    """``(title, items)`` of a feed; ``tool.output_invalid`` for anything else."""
    head = raw[:65536].lower()
    if b"<!doctype" in head or b"<!entity" in raw.lower():
        raise Failure("tool.output_invalid", "the feed declares a DTD or an entity")
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise Failure("tool.output_invalid", "the feed is not well-formed XML") from None
    if root.tag == "rss" and (channel := root.find("channel")) is not None:
        return _text(channel.find("title")), _rss_items(channel)
    if root.tag == f"{_ATOM}feed":
        return _text(root.find(f"{_ATOM}title")), _atom_items(root)
    raise Failure("tool.output_invalid", "the document is not an RSS or Atom feed")


def read(given: dict[str, Any]) -> dict[str, Any]:
    host, rest = split_url(str(given["url"]))
    base, host = free_route(host)
    answer, _ = Asking().send(base, host, "GET", rest, max_bytes=MAX_FEED_BYTES)
    broker = answer.broker_code()
    if broker is not None:
        raise Failure(broker, f"could not read the feed on {host}: {broker} (HTTP {answer.status})")
    if answer.status != 200:
        raise Failure(
            "platform.unavailable", f"could not read the feed on {host} (HTTP {answer.status})"
        )
    if answer.truncated:
        raise Failure("tool.output_invalid", "the feed is larger than the tool reads")
    title, items = parse_feed(answer.body)
    limit = int(given.get("max_items", 20))
    return {"title": title, "items": items[:limit], "truncated": len(items) > limit}
