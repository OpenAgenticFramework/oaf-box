# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``onboarding.save_profile`` carries one suggestion of what to build (OpenAgenticFramework#569).

M15 keeps it on the profile and Home offers it with **Build this**. What this package owns is that
the tool sends it at all, in one call with the answers, and that a wrong shape is refused in the box
before any call, so the model learns of it from the tool's result and can save again without it.
"""

import json
from typing import Any

import pytest

from tests.assistant_tools.test_tools import SOURCE, Box

SUGGESTION = {
    "kind": "agent",
    "title": "A support agent that answers order and shipping questions in English and Spanish",
    "request": "Build an agent that answers our customers' order and shipping questions.",
}


@pytest.fixture
def box() -> Box:
    return Box()


def _input_schema(tool: str) -> dict[str, Any]:
    manifest = json.loads((SOURCE / "oaf-extension.json").read_text())
    schema: dict[str, Any] = next(t for t in manifest["tools"] if t["name"] == tool)["input_schema"]
    return schema


def test_only_save_profile_offers_a_suggestion_with_the_servers_limits() -> None:
    offered = _input_schema("onboarding.save_profile")["properties"]["suggestion"]
    assert offered["type"] == ["object", "null"]
    assert offered["required"] == ["kind", "title", "request"]
    assert offered["additionalProperties"] is False
    fields = offered["properties"]
    assert fields["kind"]["enum"] == ["agent", "workflow"]
    assert (fields["title"]["minLength"], fields["title"]["maxLength"]) == (1, 120)
    assert (fields["request"]["minLength"], fields["request"]["maxLength"]) == (1, 2000)
    # A question counted is not the end of the wizard: M15 refuses a suggestion on one.
    assert "suggestion" not in _input_schema("onboarding.ask")["properties"]


async def test_the_answers_and_the_suggestion_go_in_one_call(box: Box) -> None:
    result = await box.run(
        "onboarding.save_profile", goals="answer shipping", suggestion=SUGGESTION
    )
    assert result.error is None, result.error
    assert box.api.operations() == ["saveOnboardingProfile"]
    assert box.api.requests[-1].body == {"goals": "answer shipping", "suggestion": SUGGESTION}
    # ``null`` is sent as it is: it clears the kept suggestion.
    cleared = await box.run("onboarding.save_profile", suggestion=None)
    assert cleared.error is None and box.api.requests[-1].body == {"suggestion": None}


@pytest.mark.parametrize(
    "wrong",
    [
        {**SUGGESTION, "kind": "app"},
        {**SUGGESTION, "title": ""},
        {**SUGGESTION, "title": "   "},
        {**SUGGESTION, "request": "x" * 2001},
        {**SUGGESTION, "title": "x" * 121},
        {"kind": "agent", "title": "No request"},
        {**SUGGESTION, "steps": []},
        "build me an agent",
    ],
)
async def test_a_wrong_suggestion_is_refused_before_any_call(box: Box, wrong: Any) -> None:
    result = await box.run("onboarding.save_profile", goals="leads", suggestion=wrong)
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert box.api.requests == []


async def test_onboarding_ask_refuses_a_suggestion(box: Box) -> None:
    result = await box.run("onboarding.ask", suggestion=SUGGESTION)
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert box.api.requests == []
