# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Google search through SerpApi (connection kind ``serpapi``; route template ``serpapi``).

``serpapi.search`` reads one page of web or news results and keeps what an agent uses: the title,
the link, the text under it, the source and the date. A full answer is tens of kilobytes of links
for a browser, so the rest is dropped here. The key is the broker's: this module never sends one,
and the route refuses a request that carries an ``api_key`` of its own.
"""

import urllib.parse
from typing import Any

from ._route import Failure, connection_route, send, service_failure

TEMPLATE = "serpapi"
PER_PAGE = 10


def _text(entry: dict[str, Any], name: str) -> str:
    value = entry.get(name)
    if isinstance(value, dict):  # a news source is sometimes an object with its name
        value = value.get("name")
    return value if isinstance(value, str) else ""


def _entries(data: dict[str, Any], name: str) -> list[dict[str, Any]]:
    listed = data.get(name)
    return [e for e in listed if isinstance(e, dict)] if isinstance(listed, list) else []


def search(given: dict[str, Any]) -> dict[str, Any]:
    news = given.get("kind", "web") == "news"
    page = int(given.get("page", 1))
    asked = {"engine": "google", "q": str(given["query"])}
    if given.get("country"):
        asked["gl"] = str(given["country"])
    if given.get("language"):
        asked["hl"] = str(given["language"])
    if page > 1:
        asked["start"] = str((page - 1) * PER_PAGE)
    if news:
        asked["tbm"] = "nws"
    answer = send(
        connection_route(TEMPLATE), "GET", "/search.json?" + urllib.parse.urlencode(asked)
    )
    if answer.status != 200:
        raise service_failure(answer, "SerpApi did not answer the search")
    data = answer.json()
    if not isinstance(data, dict):
        raise Failure("tool.output_invalid", "SerpApi did not answer an object")
    return {
        "results": [
            {name: _text(entry, name) for name in ("title", "link", "snippet", "source", "date")}
            for entry in _entries(data, "news_results" if news else "organic_results")
            if _text(entry, "link")
        ],
        "related": [q for e in _entries(data, "related_searches") if (q := _text(e, "query"))],
    }
