# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A change to the draft of a published agent says the published version does not have it.

Building an RSS workflow (8 Dec 2026), the assistant added rss.read to a published classifier,
said the agent was updated, and never asked to publish it; each workflow test ran the old version.
"""

import pytest

from tests.assistant_tools.test_tools import SCHEMA, Box

NOTE = (
    "Saved to the draft only: published version 1, which workflows and runs use, does not have "
    "it. Call agents.request_publish with agent_id {agent} when the draft is ready."
)


def test_the_draft_tools_are_at_their_new_schema_versions() -> None:
    assert (
        SCHEMA["agents.update_draft"],
        SCHEMA["agents.add_tool"],
        SCHEMA["agents.remove_tool"],
    ) == (
        3,
        2,
        2,
    )


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("agents.add_tool", {"tool_id": "rss.read"}),
        ("agents.update_draft", {"changes": {"prompt": "p2"}}),
    ],
)
async def test_a_change_to_a_published_agent_says_it_is_on_the_draft_only(
    tool: str, args: dict
) -> None:
    box = Box()
    agent = box.api.add_agent("Feed reader", state="published", current_version=1)
    out = await box.run(tool, agent_id=agent, **args)
    assert out.error is None, out.error
    assert out.output["note"] == NOTE.format(agent=agent)


async def test_a_change_to_a_never_published_agent_has_no_note() -> None:
    box = Box()
    agent = box.api.add_agent("Feed reader")
    out = await box.run("agents.update_draft", agent_id=agent, changes={"prompt": "p2"})
    assert out.error is None, out.error
    assert "note" not in out.output


async def test_a_used_publish_approval_given_again_after_a_change_says_none_is_pending() -> None:
    box = Box()
    agent = box.api.add_agent("Feed reader", tested=True, state="published", current_version=1)
    asked = await box.run("agents.request_publish", agent_id=agent)
    action = asked.output["action_id"]
    box.api.answer(action, "approve")
    done = await box.run("agents.request_publish", agent_id=agent, action_id=action)
    assert done.output["status"] == "done", done.output
    box.api.agents[agent]["unpublished_changes"] = True
    again = await box.run("agents.request_publish", agent_id=agent, action_id=action)
    assert again.error is None, again.error
    assert again.output["status"] == "already_used"
    assert again.output["note"].startswith("That approval was already used to publish version")
    assert "call agents.request_publish without action_id" in again.output["note"]


async def test_a_publish_refused_for_a_changed_draft_says_nothing_was_published() -> None:
    box = Box()
    agent = box.api.add_agent("Feed reader", tested=True, state="published", current_version=1)
    asked = await box.run("agents.request_publish", agent_id=agent)
    action = asked.output["action_id"]
    box.api.answer(action, "approve")
    box.api.fail_next("publishAgent", "agent.stale_draft")
    out = await box.run("agents.request_publish", agent_id=agent, action_id=action)
    assert out.error is not None
    assert out.error.code == "agent.stale_draft"
    assert out.error.message.startswith("Nothing was published: the draft changed")
