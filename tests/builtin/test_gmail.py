# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Gmail: search, read, send with the key's digest, and reconcile through ``gmail.find_sent``."""

import base64
import json
from email import message_from_bytes

from oaf_kernel.contracts.m05_tools import ToolCall

from oaf_box.builtin import gmail
from oaf_box.builtin._route import key_digest
from tests.builtin.broker import Answer
from tests.builtin.conftest import Box
from tests.builtin.upstream import GMAIL, KEY, SENT_ID

SEND = {"to": ["bob@example.com"], "subject": "Weekly report", "body": "Numbers."}


async def test_read_decodes_the_plain_text_part(box: Box) -> None:
    result = await box.call("gmail.read", {"id": "18f0a1"})
    assert result.output is not None, result.error
    assert result.output["body"] == "Hello from Alice\n"
    assert result.output["from"] == "Alice <alice@example.com>"


async def test_send_carries_the_keys_digest_never_the_key(box: Box) -> None:
    result = await box.call("gmail.send", SEND, KEY)
    assert result.output == {"id": SENT_ID, "thread_id": SENT_ID}
    sent = box.broker.seen[-1]
    assert (sent.route, sent.method, sent.path) == (
        GMAIL,
        "POST",
        "/gmail/v1/users/me/messages/send",
    )
    raw = json.loads(sent.body)["raw"]
    message = message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert message[gmail.IDEMPOTENCY_HEADER] == key_digest(KEY)
    assert message["Message-ID"] == gmail.message_id(KEY)
    assert KEY not in base64.urlsafe_b64decode(raw + "==").decode()


async def test_reconcile_finds_the_sent_message(box: Box) -> None:
    outcome = await box.runner.reconcile(
        ToolCall(tool_id="gmail.send", schema_version=1, input=SEND, idempotency_key=KEY)
    )
    assert outcome.outcome == "done" and outcome.result is not None
    assert outcome.result.output == {"id": SENT_ID, "thread_id": SENT_ID}


async def test_finding_nothing_is_unknown_never_not_done(box: Box) -> None:
    """An empty search is no proof the send did not happen (the index lags; Gmail may rewrite a
    Message-ID), so it must never let the caller send again."""
    other = "run_ffff.call_1"
    query = {"q": f"in:sent rfc822msgid:{gmail.message_id(other)[1:-1]}", "maxResults": "5"}
    box.broker.route(GMAIL, [Answer("GET", "/gmail/v1/users/me/messages", query=query, body={})])
    outcome = await box.runner.reconcile(
        ToolCall(tool_id="gmail.send", schema_version=1, input=SEND, idempotency_key=other)
    )
    assert outcome.outcome == "unknown"


async def test_reconcile_is_unknown_without_a_key_or_when_the_header_differs(box: Box) -> None:
    keyless = await box.call("gmail.find_sent", SEND)
    assert keyless.output == {"outcome": "unknown"}
    # A message that matches the search but carries another digest is not this call's.
    other = "run_eeee.call_2"
    query = {"q": f"in:sent rfc822msgid:{gmail.message_id(other)[1:-1]}", "maxResults": "5"}
    box.broker.route(
        GMAIL,
        [
            Answer(
                "GET",
                "/gmail/v1/users/me/messages",
                query=query,
                body={"messages": [{"id": SENT_ID}]},
            )
        ],
    )
    found = await box.call("gmail.find_sent", SEND, other)
    assert found.output == {"outcome": "unknown"}
    broken = await box.call("gmail.find_sent", SEND, "run_dddd.call_3")  # the search is refused
    assert broken.output == {"outcome": "unknown"}


async def test_an_expired_grant_is_needs_attention(box: Box) -> None:
    box.broker.route(
        GMAIL,
        [
            Answer(
                "GET",
                "/gmail/v1/users/me/messages/gone",
                query={"format": "full"},
                status=401,
                body={},
            )
        ],
    )
    result = await box.call("gmail.read", {"id": "gone"})
    assert result.error is not None and result.error.code == "connection.needs_attention"
