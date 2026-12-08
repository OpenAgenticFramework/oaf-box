# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A workflow step whose agent has no tools is named: it cannot open a link it is given.

Building an RSS workflow (8 Dec 2026), the assistant passed the feed addresses to a classifier
with no tools. It classified the addresses themselves and the test succeeded. ``workflows.get``,
``workflows.request_test_run`` and ``workflows.request_publish`` now say so. They warn and never
refuse.
"""

from typing import Any

import pytest

from tests.assistant_tools.test_agent_draft_newer import _card, _workflow
from tests.assistant_tools.test_tools import Box

#: Written out, not imported: the words the model and the person read are the expectation.
WARNING = (
    'Warning: step classify uses the agent "News topic classifier", which has no tools, so it '
    "cannot read a link it is given. To read a feed or page, add rss.read or web.fetch "
    "(agents.add_tool), put the host in its allowed_hosts and publish the agent."
)
RSS = [{"tool_id": "rss.read", "schema_version": 1}]


def _agent(box: Box, tools: list[dict[str, Any]]) -> str:
    return box.api.add_agent(
        "News topic classifier", state="published", current_version=1, tools=tools
    )


async def test_get_names_an_agent_step_whose_agent_has_no_tools() -> None:
    box = Box()
    wf = _workflow(box, _agent(box, []))
    out = await box.run("workflows.get", workflow_id=wf)
    assert out.error is None, out.error
    assert out.output["note"] == WARNING


async def test_get_says_nothing_when_the_agent_has_a_tool() -> None:
    box = Box()
    wf = _workflow(box, _agent(box, RSS))
    out = await box.run("workflows.get", workflow_id=wf)
    assert out.error is None, out.error
    assert "note" not in out.output


@pytest.mark.parametrize(
    ("tool", "args"),
    [("workflows.request_test_run", {"input": {"title": "x"}}), ("workflows.request_publish", {})],
)
async def test_a_request_warns_the_assistant_and_the_card(tool: str, args: dict[str, Any]) -> None:
    box = Box()
    wf = _workflow(box, _agent(box, []))
    out = await box.run(tool, workflow_id=wf, **args)
    assert out.error is None, out.error
    assert out.output["status"] == "waiting_for_approval"
    assert out.output["note"].startswith(WARNING)
    assert WARNING in _card(box, out.output["action_id"])


NO_HOSTS = (
    'Warning: step classify uses the agent "News topic classifier", whose rss.read has no allowed '
    "host, so it reaches no site: put the hosts it reads in its allowed_hosts "
    "(agents.update_draft) and publish the agent."
)


async def test_get_names_an_agent_whose_web_tool_has_no_allowed_host() -> None:
    box = Box()
    agent = box.api.add_agent(
        "News topic classifier", state="published", current_version=1, tools=RSS, allowed_hosts=[]
    )
    out = await box.run("workflows.get", workflow_id=_workflow(box, agent))
    assert out.error is None, out.error
    assert out.output["note"] == NO_HOSTS


async def test_get_says_nothing_when_the_web_tool_has_a_host() -> None:
    box = Box()
    agent = box.api.add_agent(
        "News topic classifier",
        state="published",
        current_version=1,
        tools=RSS,
        allowed_hosts=["feeds.bbci.co.uk"],
    )
    out = await box.run("workflows.get", workflow_id=_workflow(box, agent))
    assert out.error is None, out.error
    assert "note" not in out.output


def _addressed_workflow(box: Box, agent: str) -> str:
    wf = _workflow(box, agent)
    box.api.workflows[wf]["graph"]["edges"][0]["mapping"] = {"fields": {"task": "item.url"}}
    return wf


async def test_an_agent_given_an_address_is_told_what_it_lacks_before_its_first_publish() -> None:
    box = Box()
    agent = box.api.add_agent("Feed reader", tools=[], allowed_hosts=[])
    out = await box.run("workflows.get", workflow_id=_addressed_workflow(box, agent))
    assert out.error is None, out.error
    assert out.output["note"] == (
        'Warning: step classify gives the agent "Feed reader" a web address to read, and the agent '
        "lacks rss.read or web.fetch (agents.add_tool), the sites' hosts in allowed_hosts, an "
        "output_schema with an items list of the fields asked: add it and publish the agent."
    )


async def test_an_agent_given_an_address_with_all_it_needs_gets_no_warning() -> None:
    box = Box()
    schema = {"type": "object", "properties": {"items": {"type": "array"}}}
    agent = box.api.add_agent(
        "Feed reader",
        state="published",
        current_version=1,
        tools=RSS,
        allowed_hosts=["feeds.bbci.co.uk"],
        output_schema=schema,
    )
    out = await box.run("workflows.get", workflow_id=_addressed_workflow(box, agent))
    assert out.error is None, out.error
    assert "note" not in out.output
