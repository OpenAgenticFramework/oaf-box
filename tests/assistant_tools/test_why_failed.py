# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A run refused because its agent's output schema is invalid is told apart from one whose answer
did not match a good schema (oaf-box#17).

The engine's line for the first is ``request.validation status=400 field=schema keyword=...
at=...``. The assistant read it as an answer that did not match, and ``at=`` as a field the model
should have returned. The lines below are what oaf-engines writes for those schemas, copied from it.
"""

from typing import Any

import pytest

from oaf_box.assistant_tools import runs
from tests.assistant_tools.test_tools import Box

RUN = "run_01a23a088d857a8082bdb393b7586819"
LINE = "the model call failed: request.validation status=400 field=schema"
#: ``required`` written inside ``properties``.
REFUSED = f"{LINE} keyword=type at=properties/<redacted>"
NO_MATCH = "the answer did not match the output schema after one repair turn"


def _events(code: str, message: str | None) -> list[dict[str, Any]]:
    payload = {"code": code} if message is None else {"code": code, "message": message}
    return [
        {"id": f"evt_{seq}", "type": type_, "epoch": 1, "seq": seq, "payload": given}
        for seq, (type_, given) in enumerate(
            [("run.run.started", {}), ("run.engine.failed", payload), ("run.run.failed", {})], 1
        )
    ]


@pytest.fixture
def box() -> Box:
    return Box()


async def _both(box: Box, code: str, message: str | None) -> list[dict[str, Any]]:
    """What the assistant reads about the failed run, from each tool it can ask."""
    box.api.run_statuses[RUN] = ["failed"]
    box.api.events[RUN] = _events(code, message)
    answers = [await box.run("runs.get", run_id=RUN), await box.run("runs.events", run_id=RUN)]
    assert [a.error for a in answers] == [None, None]
    return [a.output for a in answers]


@pytest.mark.parametrize(
    "at",
    ["properties/<redacted>", "properties/<redacted>/type", "allOf/0/type", "$defs/<redacted>"],
)
async def test_a_refused_schema_is_the_agents_and_at_is_a_place_in_it(box: Box, at: str) -> None:
    for said in await _both(box, "engine.llm_error", f"{LINE} keyword=type at={at}"):
        assert said["why_failed"] == {
            "cause": "agent_output_schema_invalid",
            "answer_produced": False,
            "at_in_output_schema": at,
        }
        note = said["note"]
        assert "the agent's own output schema (output_schema) is not a valid JSON Schema" in note
        assert f"at {at}: a place inside that schema, never a field the model" in note
        assert "no answer was produced" in note
        # The assistant may have written that schema itself a few turns ago.
        assert "say so and offer to fix it before anything else" in note


async def test_a_schema_wrong_at_its_top_level_or_with_no_place(box: Box) -> None:
    for said in await _both(box, "engine.llm_error", f"{LINE} keyword=type at=(root)"):
        assert "The fault is at the top level of that schema." in said["note"]
    for said in await _both(box, "engine.llm_error", LINE):
        assert "at_in_output_schema" not in said["why_failed"]
        assert "the run does not say where" in said["note"]


@pytest.mark.parametrize("message", [NO_MATCH, None])
async def test_an_answer_that_did_not_match_is_still_explained_as_that(
    box: Box, message: str | None
) -> None:
    """With no message too: a summary-only run keeps the code alone."""
    for said in await _both(box, "engine.output_invalid", message):
        assert said["why_failed"] == {"cause": "answer_did_not_match_output_schema"}
        assert said["note"] == runs.ANSWER_MISMATCH
        assert "the model's final answer did not match" in said["note"]


@pytest.mark.parametrize(
    "message",
    [
        "the model call failed: request.validation status=400 field=base_url",
        "the model call failed: request.validation status=422 loc=body.messages",
        "the model call failed: request.validation status=400 provider_status=400 "
        'provider_message="Invalid field=schema at=properties"',
        "the model call failed: request.validation status=400 field=schema provider_status=400",
        "the model call failed: provider.unavailable status=503 field=schema",
        None,
    ],
)
async def test_any_other_failure_keeps_its_own_words(box: Box, message: str | None) -> None:
    """A provider's own words that hold ``field=schema`` are not the refusal either."""
    for said in await _both(box, "engine.llm_error", message):
        assert "why_failed" not in said and "note" not in said


async def test_the_reason_comes_before_the_failed_tool_calls(box: Box) -> None:
    box.api.run_statuses[RUN] = ["failed"]
    events = _events("engine.llm_error", REFUSED)
    refused = {"code": "tool.host_not_allowed", "message": "not allowed"}
    events[0] |= {
        "type": "run.tool_call.completed",
        "payload": {"tool_id": "web.fetch", "error": refused},
    }
    box.api.events[RUN] = events
    said = (await box.run("runs.get", run_id=RUN)).output
    assert said["why_failed"]["cause"] == "agent_output_schema_invalid"
    assert said["failed_tool_calls"] == [{"tool_id": "web.fetch", **refused}]
    assert said["note"].startswith("This run failed because the agent's own output schema")
    assert said["note"].endswith(runs.FAILED_CALLS.format(count=1))
