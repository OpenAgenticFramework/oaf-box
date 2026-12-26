# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Output nodes and step outputs: files by reference, large results as ``ItemsRef``."""

from typing import Any

import httpx
import pytest
from oaf_kernel.contracts.m09_orchestrator import ItemsRef, ToolPin

from oaf_box.agent.errors import Refused
from oaf_box.executor import files
from oaf_box.executor.files import items_jsonl
from oaf_box.executor.outputs import file_pin
from tests.executor.conftest import BoxLost, Lab, StubTools, assignment, descriptor
from tests.fake_api import RELAY_BODY_LIMIT

HTTP = ToolPin(
    package="oaf/builtin",
    package_version="1.0.0",
    tool_id="http.request",
    schema_version=1,
    identity_digest="sha256:" + "b" * 64,
)
SEND = ToolPin(
    package="oaf/builtin",
    package_version="1.0.0",
    tool_id="gmail.send",
    schema_version=1,
    identity_digest="sha256:" + "b" * 64,
)


async def test_large_result_uploaded_and_reported_as_reference(lab: Lab) -> None:
    items = [{"n": i, "text": "x" * 40} for i in range(20)]
    threshold = 256
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("data.set", items, {"fields": {"seen": True}}, threshold=threshold)
    )
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    port = result.outputs["main"]
    assert isinstance(port, ItemsRef)
    expected = [{**i, "seen": True} for i in items]
    stored = lab.api.files[port.file_id]
    assert stored == items_jsonl(expected)
    assert (port.count, port.size_bytes) == (20, len(stored))


async def test_a_result_within_the_threshold_stays_inline(lab: Lab) -> None:
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("data.set", [{"n": 1}], {"fields": {"seen": True}})
    )
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.outputs["main"] == [{"n": 1, "seen": True}]
    assert lab.api.files == {}


def _report_bytes(lab: Lab) -> int:
    """The body of the one ``reportStepResult`` the box sent."""
    [sent] = [r for r in lab.api.requests if r.url.path.endswith("/result")]
    return len(sent.content)


async def test_a_result_under_the_threshold_but_over_the_relay_cap_goes_by_reference(
    lab: Lab,
) -> None:
    """oaf-box#21: the threshold is 10 MB by default but the API relay refuses a body over 1 MiB,
    so a port between the two is stored, not sent inline and refused with a 413."""
    items = [{"n": i, "text": "x" * 1000} for i in range(1100)]
    assert 1024 * 1024 < files.port_inline_bytes(items) < 10 * 1_048_576
    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", items, {"fields": {}}))
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "succeeded"
    port = result.outputs["main"]
    assert isinstance(port, ItemsRef)
    assert lab.api.files[port.file_id] == items_jsonl(items)
    assert _report_bytes(lab) <= RELAY_BODY_LIMIT


async def test_a_port_that_fits_but_whose_report_would_not_goes_by_reference(lab: Lab) -> None:
    """The cap is on the whole request, so a port a few bytes under 1 MiB is still stored when
    the rest of the report would carry the body over it."""
    item_bytes = files.port_inline_bytes([{"text": ""}])
    items = [{"text": "x" * (RELAY_BODY_LIMIT - item_bytes - 10)}]
    assert files.port_inline_bytes(items) < RELAY_BODY_LIMIT
    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", items, {"fields": {}}))
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert isinstance(result.outputs["main"], ItemsRef)
    assert _report_bytes(lab) <= RELAY_BODY_LIMIT


async def test_a_port_well_under_the_relay_cap_stays_inline(lab: Lab) -> None:
    items = [{"n": i, "text": "x" * 1000} for i in range(900)]
    lab.api.orchestrator.assign_step(lab.run_id, assignment("data.set", items, {"fields": {}}))
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.outputs["main"] == items
    assert lab.api.files == {}


async def test_items_and_settings_by_reference_are_read_from_the_run_files(lab: Lab) -> None:
    items = [{"n": i} for i in range(3)]
    settings = [{"fields": {"double": i * 2}} for i in range(3)]
    items_id, settings_id = "file_" + "1" * 32, "file_" + "2" * 32
    lab.api.files[items_id] = items_jsonl(items)
    lab.api.files[settings_id] = items_jsonl(settings)
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "data.set",
            ItemsRef(file_id=items_id, count=3, size_bytes=len(lab.api.files[items_id] or b"")),
            ItemsRef(
                file_id=settings_id, count=3, size_bytes=len(lab.api.files[settings_id] or b"")
            ),
        ),
    )
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.outputs["main"] == [{"n": i, "double": i * 2} for i in range(3)], result
    assert lab.api.downloads == 2


async def test_a_stored_list_longer_than_it_says_is_unreadable_not_truncated(lab: Lab) -> None:
    """The download is bounded by the size the reference names: a file that is longer is refused
    while it is read, and the step fails as ``step.file_unreadable``."""
    data = items_jsonl([{"n": i} for i in range(50)])
    file_id = "file_" + "3" * 32
    lab.api.files[file_id] = data
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "data.set",
            ItemsRef(file_id=file_id, count=50, size_bytes=len(data) // 2),
            {"fields": {}},
        ),
    )
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "failed" and result.outputs == {}
    assert result.error is not None and result.error.code == "step.file_unreadable"


async def test_a_stored_list_with_another_count_is_unreadable(lab: Lab) -> None:
    data = items_jsonl([{"n": 1}, {"n": 2}])
    file_id = "file_" + "4" * 32
    lab.api.files[file_id] = data
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "data.set", ItemsRef(file_id=file_id, count=3, size_bytes=len(data)), {"fields": {}}
        ),
    )
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.error is not None and result.error.code == "step.file_unreadable"


def _allow_files(lab: Lab) -> None:
    for kind in ("output.write_file", "output.artifact"):
        lab.allow(file_pin(kind), approval_off=True, reconcile=False)


async def test_write_file_and_artifact_carry_a_file_reference(lab: Lab) -> None:
    _allow_files(lab)
    o = lab.api.orchestrator
    o.assign_step(
        lab.run_id,
        assignment(
            "output.write_file",
            [{"n": 1}],
            {"name": "a.txt", "content_type": "text/plain", "content": "héllo"},
        ),
    )
    o.assign_step(
        lab.run_id,
        assignment(
            "output.artifact",
            [{"n": 1}, {"n": 2}],
            [
                {"name": f"r{i}.json", "content_type": "application/json", "content": {"i": i}}
                for i in range(2)
            ],
        ),
    )
    await lab.executor(lab.box(), StubTools(())).run()
    written, artifacts = (r.outputs["main"] for r in o.step_results(lab.run_id))
    [item] = written  # type: ignore[misc]
    ref = item["file"]
    assert set(ref) == {"$file", "name", "content_type", "size"}
    assert lab.api.files[ref["$file"]] == "héllo".encode()
    assert ref["size"] == len("héllo".encode())
    ids = [i["file"]["$file"] for i in artifacts]  # type: ignore[index, union-attr]
    assert [lab.api.files[f] for f in ids] == [b'{"i":0}', b'{"i":1}']
    [produced] = [e for e in lab.api.received if e.type == "run.output.produced"]
    assert produced.payload["file_ids"] == ids


async def test_webhook_posts_json_through_the_pinned_http_tool_and_the_ledger(lab: Lab) -> None:
    lab.allow(HTTP, approval_off=True, reconcile=False)
    tools = StubTools((descriptor(HTTP, effect="write_act"),))
    tools.answer = lambda call: __import__(
        "oaf_kernel.contracts.m05_tools", fromlist=["ToolResult"]
    ).ToolResult(output={"status": 202}, untrusted=False)
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "output.webhook",
            [{"n": 1}],
            {"path": "/in", "body": {"n": 1}},
            tool=HTTP,
        ),
    )
    await lab.executor(lab.box(), tools).run()
    assert tools.effects == [{"method": "POST", "path": "/in", "json": {"n": 1}}]
    assert tools.keys[0] is not None  # a ledgered write
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.outputs["main"] == [{"n": 1, "webhook": {"status": 202}}]


@pytest.mark.parametrize(
    ("approval_off", "safe_after_untrusted", "sent"),
    [(False, False, 0), (False, True, 0), (True, False, 0), (True, True, 1)],
)
async def test_a_webhook_of_an_untrusted_run_waits_for_a_person_unless_both_settings_are_on(
    lab: Lab, approval_off: bool, safe_after_untrusted: bool, sent: int
) -> None:
    """A run a webhook or a watcher started has read content nobody here wrote. Its step leaves
    the box waiting with one approval pending and nothing sent; the last row is the control."""
    lab.allow(
        HTTP,
        approval_off=approval_off,
        reconcile=False,
        safe_after_untrusted=safe_after_untrusted,
    )
    lab.api.orchestrator._rows[lab.run_id].untrusted_input_seen = True
    tools = StubTools((descriptor(HTTP, effect="write_act"),))
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("output.webhook", [{"n": 1}], {"path": "/in"}, tool=HTTP)
    )
    client = lab.box()
    await lab.executor(client, tools).run()
    assert len(tools.effects) == sent
    assert client.waiting is (sent == 0)
    assert len(await lab.pending("tool_approval")) == 1 - sent


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"url": "https://hooks.example.com/in"}, "path"),  # saved before the step took a path
        ({"path": "https://hooks.example.com/in"}, "path"),
        ({"path": "in"}, "path"),
        ({"path": ""}, "path"),
        ({"path": "/https://hooks.example.com/in"}, "path"),
        ({"path": "/a\r\nHost: other.example"}, "path"),
        ({"path": "/a\x00"}, "path"),
        ({"path": "/..\\..\\in"}, "path"),
        ({"path": "/in", "body": [1]}, "body"),
    ],
)
async def test_a_webhook_with_no_path_or_no_json_body_sends_nothing(
    lab: Lab, settings: dict[str, Any], named: str
) -> None:
    lab.allow(HTTP, approval_off=True, reconcile=False, safe_after_untrusted=True)
    tools = StubTools((descriptor(HTTP, effect="write_act"),))
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("output.webhook", [{"n": 1}], settings, tool=HTTP)
    )
    await lab.executor(lab.box(), tools).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "failed" and tools.effects == []
    [error] = result.item_errors
    assert error.details == {"reason": "setting_invalid", "setting": named}


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("/people/John Smith", "/people/John%20Smith"),
        ("/people/niño?q=año nuevo", "/people/ni%C3%B1o?q=a%C3%B1o%20nuevo"),
        ("/a%20b/%C3%B1", "/a%20b/%C3%B1"),  # already encoded: not encoded twice
        ("/off/100%/x", "/off/100%25/x"),
        ("/tags/C#", "/tags/C%23"),
        ("/in?link=https://example.com/a", "/in?link=https%3A//example.com/a"),
        ("/hooks/a.b-c_d~e/@me:1;v=2,3?x=1&y=2+3", "/hooks/a.b-c_d~e/@me:1;v=2,3?x=1&y=2+3"),
        # The broker refuses these: they reach it as they were written.
        ("/../x", "/../x"),
        ("/%2e%2e/x", "/%2e%2e/x"),
        ("//other.example/x", "//other.example/x"),
    ],
)
async def test_a_webhooks_path_made_from_data_is_encoded_once(
    lab: Lab, given: str, sent: str
) -> None:
    lab.allow(HTTP, approval_off=True, reconcile=False)
    tools = StubTools((descriptor(HTTP, effect="write_act"),))
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("output.webhook", [{"n": 1}], {"path": given}, tool=HTTP)
    )
    await lab.executor(lab.box(), tools).run()
    assert [e["path"] for e in tools.effects] == [sent]


async def test_message_sends_through_the_pinned_send_tool(lab: Lab) -> None:
    lab.allow(SEND, approval_off=True, reconcile=True)
    tools = StubTools((descriptor(SEND, effect="write_act", reconcile=True),))
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "output.message",
            [{"n": 1}],
            {"to": "a@example.com", "subject": "Hi", "body": "Hello"},
            tool=SEND,
        ),
    )
    await lab.executor(lab.box(), tools).run()
    assert tools.effects == [{"to": ["a@example.com"], "subject": "Hi", "body": "Hello"}]
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "succeeded"


async def test_a_file_written_before_a_lost_box_is_not_written_again(lab: Lab) -> None:
    """The file was stored and recorded, then the box died before reporting the step: the new
    claim's attempt answers the item from the ledger with the same file, and no second file is
    created."""
    _allow_files(lab)
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "output.write_file",
            [{"n": 1}],
            {"name": "a", "content_type": "text/plain", "content": "a"},
        ),
    )
    first = lab.box()

    async def lost(step_id: str, result: object) -> None:
        raise BoxLost()

    first.report_step_result = lost  # type: ignore[method-assign]
    with pytest.raises(BoxLost):
        await lab.executor(first, StubTools(())).run()
    assert len(lab.api.files) == 1
    await lab.executor(lab.box(reclaim=True), StubTools(())).run()
    assert len(lab.api.files) == 1
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    [item] = result.outputs["main"]  # type: ignore[misc]
    assert item["file"]["$file"] in lab.api.files


async def test_a_file_write_waits_for_approval_when_m9_says_so(lab: Lab) -> None:
    """A file output node is a write under the one approval gate, like any other."""
    lab.allow(file_pin("output.write_file"), approval_off=False, reconcile=False)
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "output.write_file",
            [{"n": 1}],
            {"name": "a", "content_type": "text/plain", "content": "a"},
        ),
    )
    client = lab.box()
    await lab.executor(client, StubTools(())).run()
    assert lab.api.files == {}
    assert client.waiting is True


async def test_a_port_over_the_read_bound_is_never_stored(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``store_port`` and ``load_items`` share one bound: a list no box could read back is the
    step's ``step.output_too_large``, and nothing is uploaded."""
    monkeypatch.setattr(files, "MAX_REFERENCE_BYTES", 300)
    items = [{"n": i, "text": "x" * 40} for i in range(20)]
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("data.set", items, {"fields": {}}, threshold=100)
    )
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "failed" and result.outputs == {}
    assert result.error is not None and result.error.code == "step.output_too_large"
    assert lab.api.files == {}


def _one_file(lab: Lab) -> None:
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment(
            "output.artifact",
            [{"n": 1}],
            {"name": "digest.json", "content_type": "application/json", "content": {"n": 1}},
        ),
    )


@pytest.mark.parametrize("lost", ["during_the_upload", "before_the_record"])
async def test_a_file_output_retried_after_a_box_exit_stores_exactly_one_file(
    lab: Lab, lost: str
) -> None:
    """OpenAgenticFramework#655: the box exits during the upload, or after the bytes are stored and
    before the ledger was told. The next claim's attempt saves the same one file and the step
    succeeds; nobody is asked."""
    _allow_files(lab)
    _one_file(lab)
    first = lab.box()

    async def exits(*_: object, **__: object) -> None:
        raise BoxLost()

    if lost == "during_the_upload":
        sent = first._send

        async def send(method: str, url: str, **kw: object) -> object:
            if method == "PUT":
                raise BoxLost()
            return await sent(method, url, **kw)  # type: ignore[arg-type]

        first._send = send  # type: ignore[method-assign, assignment]
    else:
        first.complete_operation = exits  # type: ignore[method-assign, assignment]
    with pytest.raises(BoxLost):
        await lab.executor(first, StubTools(())).run()
    [(file_id, before)] = lab.api.files.items()
    assert (before is None) == (lost == "during_the_upload")

    await lab.executor(lab.box(reclaim=True), StubTools(())).run()
    assert lab.api.files == {file_id: b'{"n":1}'}
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.status == "succeeded", result
    [item] = result.outputs["main"]  # type: ignore[misc]
    assert item["file"] == {
        "$file": file_id,
        "name": "digest.json",
        "content_type": "application/json",
        "size": 7,
    }
    assert await lab.pending("unknown_outcome") == []
    [produced] = [e for e in lab.api.received if e.type == "run.output.produced"]
    assert produced.payload["file_ids"] == [file_id]


async def test_the_ledger_key_is_the_write_key(lab: Lab) -> None:
    """One key per item, from the ledger; a list over the threshold carries none."""
    _allow_files(lab)
    settings = [{"name": "a", "content_type": "text/plain", "content": c} for c in ("x", "y")]
    lab.api.orchestrator.assign_step(
        lab.run_id,
        assignment("output.write_file", [{"n": 1}, {"n": 2}], settings, threshold=1),
    )
    await lab.executor(lab.box(), StubTools(())).run()
    keys = {e.payload["ledger_key"] for e in lab.api.received if e.type == "run.tool_call.started"}
    assert len(keys) == 2 and set(lab.api.write_keys) == keys
    assert len(lab.api.files) == 3  # the two items' files, and the step's list


async def test_an_upload_refused_as_already_uploaded_is_not_success(lab: Lab) -> None:
    """M18 answers that code for a file another upload only claimed: no bytes are stored, so the
    attempt ends as a refused call does and nothing is recorded as succeeded."""
    _allow_files(lab)
    _one_file(lab)
    box = lab.box()
    sent = box._send

    async def send(method: str, url: str, **kw: object) -> httpx.Response:
        if method == "PUT":
            return httpx.Response(
                409, json={"error": {"code": "file.already_uploaded", "details": {}}}
            )
        return await sent(method, url, **kw)  # type: ignore[arg-type]

    box._send = send  # type: ignore[method-assign, assignment]
    with pytest.raises(Refused) as refused:
        await lab.executor(box, StubTools(())).run()
    assert refused.value.code == "file.already_uploaded"
    assert list(lab.api.files.values()) == [None]
    # The next claim stores it.
    await lab.executor(lab.box(reclaim=True), StubTools(())).run()
    assert list(lab.api.files.values()) == [b'{"n":1}']


async def test_already_uploaded_without_a_write_key_is_a_refusal(lab: Lab) -> None:
    box = lab.box()

    async def send(method: str, url: str, **kw: object) -> httpx.Response:
        return httpx.Response(
            409,
            json={"error": {"code": "file.already_uploaded", "details": {"file_id": "fil_x"}}},
        )

    box._send = send  # type: ignore[method-assign, assignment]
    with pytest.raises(Refused):
        await box.save_file("a", "text/plain", b"a")
    assert await box.save_file("a", "text/plain", b"a", "k") == "fil_x"
