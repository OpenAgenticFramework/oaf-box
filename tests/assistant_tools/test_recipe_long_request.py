# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A long request is searched, never bounced back to the person (OpenAgenticFramework#56).

``listRecipes`` refuses a ``q`` over 200 characters. ``recipes.find`` declared the same limit, so
the box refused the call before the tool ran, and the model told the person to shorten the
request. Now the tool takes the request at any length and shortens the query itself.
"""

import pytest
from oaf_kernel.workflows.recipes import MAX_QUERY_LENGTH

from oaf_box.assistant_tools import workflows
from tests.assistant_tools.test_tools import Box, _descriptors

LONG_REQUEST = (
    "Every morning at seven, read the RSS feeds of three news sites I follow, keep only the "
    "articles about open source licensing or software supply chain security, classify each one "
    "by topic and urgency, and save the result as a JSON file I can download, then email me a "
    "short summary of the most urgent ones."
)


@pytest.fixture
def box() -> Box:
    return Box()


def test_the_tool_states_no_length_limit_on_the_task() -> None:
    tool = next(d for d in _descriptors() if d.tool_id == "recipes.find")
    assert tool.schema_version == 2
    assert "maxLength" not in tool.input_schema["properties"]["q"]


async def test_a_long_request_is_searched_not_refused(box: Box) -> None:
    assert len(LONG_REQUEST) > MAX_QUERY_LENGTH
    result = await box.run("recipes.find", q=LONG_REQUEST)
    assert result.error is None, result.error
    assert result.output["items"], "the shortened query matched no recipe"
    sent = box.api.requests[-1].query["q"]
    assert 0 < len(sent) <= MAX_QUERY_LENGTH
    assert LONG_REQUEST.startswith(sent)
    assert LONG_REQUEST[len(sent)] == " ", "cut inside a word"


def test_the_query_is_cut_at_a_word_and_whitespace_is_folded() -> None:
    assert workflows.recipe_query("  read   an\nRSS feed ") == "read an RSS feed"
    words = " ".join(["feed"] * 100)
    assert workflows.recipe_query(words) == " ".join(["feed"] * 40)
    assert workflows.recipe_query("x" * 500) == "x" * MAX_QUERY_LENGTH


def test_the_box_states_the_apis_limit() -> None:
    """The tool is standard library only, so it keeps its own copy of the kernel's limit."""
    assert workflows.MAX_RECIPE_QUERY == MAX_QUERY_LENGTH
