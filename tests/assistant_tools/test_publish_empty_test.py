# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A workflow publish is not asked for while its latest test succeeded with an empty output.

Building an RSS workflow (8 Dec 2026), the join step wrote "[]", ``runs.get`` said the output was
empty, and the assistant asked to publish anyway; the person approved a workflow that saves
nothing. ``workflows.request_publish`` now reads that test run and creates no card.
"""

from tests.assistant_tools.test_tools import SCHEMA, Box

#: Written out, not imported: the words the model reads are the expectation.
EMPTY = (
    "No publish card was created: the latest test run ({run_id}) succeeded but its output is "
    "empty. Find the step where the items were lost (runs.events), fix it and test again; if you "
    "cannot, tell the person what is empty and why."
)
FILE = {"name": "news.json", "$file": "fil_1", "content_type": "application/json"}


def _tested(output: object) -> tuple[Box, str, str]:
    box = Box()
    wf = box.api.add_workflow(tested=False)
    run = box.api.add_run("workflow", wf, status="succeeded")
    box.api.run_statuses[run] = ["succeeded"]
    box.api.run_fields[run] = {"output": output, "data_kept": True}
    return box, wf, run


async def test_an_empty_test_output_creates_no_card() -> None:
    box, wf, run = _tested({"items": [{"file": {**FILE, "size": 2}, "items": []}]})
    out = await box.run("workflows.request_publish", workflow_id=wf)
    assert out.error is None, out.error
    assert out.output["status"] == "test_output_empty"
    assert out.output["note"] == EMPTY.format(run_id=run)
    assert not [r for r in box.api.requests if r.operation == "createPendingAction"]


async def test_a_test_output_with_items_gets_its_card() -> None:
    box, wf, _ = _tested({"items": [{"file": {**FILE, "size": 900}, "items": [{"title": "x"}]}]})
    out = await box.run("workflows.request_publish", workflow_id=wf)
    assert out.error is None, out.error
    assert out.output["status"] == "waiting_for_approval"


def test_the_tool_is_at_schema_version_4() -> None:
    assert SCHEMA["workflows.request_publish"] == 4
