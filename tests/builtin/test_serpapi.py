# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Google search through SerpApi: what is asked, what is kept, and each refusal."""

import urllib.parse

import pytest

from tests.builtin.broker import Answer
from tests.builtin.conftest import Box
from tests.builtin.upstream import SERPAPI


async def test_a_search_keeps_the_useful_fields_alone(box: Box) -> None:
    result = await box.call(
        "serpapi.search", {"query": "dog food delivery chile", "country": "cl", "language": "es"}
    )
    assert result.output == {
        "results": [
            {
                "title": "RedPet Chile",
                "link": "https://redpet.example/",
                "snippet": "Alimento para perros con despacho.",
                "source": "RedPet",
                "date": "",
            }
        ],
        "related": ["Pet delivery Chile"],
    }
    # The broker adds the key; the tool's own request names none.
    assert "api_key" not in box.broker.seen[-1].query


async def test_news_and_a_later_page(box: Box) -> None:
    entry = {
        "title": "Día del perro",
        "link": "https://news.example/a",
        "source": {"name": "ADN Radio"},
        "date": "24-04-2026",
        "snippet": "Cada 24 de abril.",
    }
    box.broker.routes[SERPAPI] = [Answer("GET", "/search.json", body={"news_results": [entry]})]
    result = await box.call("serpapi.search", {"query": "perros", "kind": "news", "page": 3})
    assert result.output is not None
    assert result.output["results"] == [dict(entry, source="ADN Radio")]
    assert dict(urllib.parse.parse_qsl(box.broker.seen[-1].query)) == {
        "engine": "google",
        "q": "perros",
        "start": "20",
        "tbm": "nws",
    }


async def test_nothing_found_is_an_empty_list(box: Box) -> None:
    body = {"error": "Google hasn't returned any results for this query."}
    box.broker.routes[SERPAPI] = [Answer("GET", "/search.json", body=body)]
    result = await box.call("serpapi.search", {"query": "qzxvwkjh"})
    assert result.output == {"results": [], "related": []}


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "tool.input_invalid"),
        (401, "connection.needs_attention"),
        (429, "broker.rate_limited"),
        (500, "platform.unavailable"),
    ],
)
async def test_a_refusal_names_its_cause_and_never_the_services_text(
    box: Box, status: int, code: str
) -> None:
    body = {"error": "planted upstream text"}
    box.broker.routes[SERPAPI] = [Answer("GET", "/search.json", status=status, body=body)]
    result = await box.call("serpapi.search", {"query": "perros"})
    assert result.error is not None and result.error.code == code
    assert "planted" not in result.error.message
