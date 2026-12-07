# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``masking.install()`` and the ledger client the library offers its callers."""

import io
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from oaf_kernel.contracts.m05_tools import ReconcileOutcome, ToolCall, ToolError, ToolResult
from oaf_kernel.contracts.m09_orchestrator import OperationOutcome, ToolPin
from pydantic import SecretStr

from oaf_box.agent.client import args_digest
from oaf_box.library import Ledger, masking, outcome_of

BROKER = "oaf-broker-planted-masking-0001"
RUN = "oaf-run-planted-masking-0002"
MINTED = "minted-planted-masking-0003"


@pytest.fixture
def captured() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("oaf_box.test_masking")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield stream
    logger.removeHandler(handler)


def test_install_masks_both_tokens_and_a_minted_value_on_every_handler(
    captured: io.StringIO,
) -> None:
    masking.install(SecretStr(BROKER), SecretStr(RUN), None)
    masking.remember(MINTED)
    log = logging.getLogger("oaf_box.test_masking")
    log.info("broker %s run %s minted %s", BROKER, RUN, MINTED)
    text = captured.getvalue()
    assert "broker" in text and "minted" in text  # the line itself was written
    assert BROKER not in text and RUN not in text and MINTED not in text
    # One filter, however often install runs.
    first = masking.install()
    assert first is masking.install() is masking.masking_filter()
    handler = logging.getLogger("oaf_box.test_masking").handlers[0]
    assert handler.filters.count(first) == 1


def test_a_handler_added_later_is_attached_explicitly(captured: io.StringIO) -> None:
    masking.install(BROKER)
    stream = io.StringIO()
    late = logging.StreamHandler(stream)
    masking.attach(late)
    log = logging.getLogger("oaf_box.test_masking.late")
    log.addHandler(late)
    log.warning("token %s", BROKER)
    log.removeHandler(late)
    assert BROKER not in stream.getvalue() and "token" in stream.getvalue()


class _Client:
    """Records what the ledger sends; answers like M9."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    async def begin_operation(
        self,
        step_id: str,
        item_index: int,
        tool: ToolPin,
        digest: str,
        proposed_call: Any = None,
    ) -> Any:
        # The proposed call is recorded too: a fake whose signature stops at the digest cannot
        # tell a caller that sends the call from one that does not, which is how the first
        # version of this change passed its tests while sending nothing.
        self.sent.append(("begin", (step_id, item_index, tool.tool_id, digest, proposed_call)))
        return {"key": "op-key"}

    async def complete_operation(self, key: str, outcome: OperationOutcome) -> dict[str, Any]:
        self.sent.append(("complete", (key, outcome)))
        return {}


async def test_the_ledger_sends_the_digest_and_records_outcomes() -> None:
    client = _Client()
    ledger = Ledger(client)  # type: ignore[arg-type]
    pin = ToolPin(
        package="acme/tools",
        package_version="1.0.0",
        tool_id="acme.send",
        schema_version=1,
        identity_digest="sha256:" + "a" * 64,
    )
    call = ToolCall(tool_id="acme.send", schema_version=1, input={"to": "x"})
    await ledger.begin("step-1", 0, pin, call)
    assert client.sent[0][0] == "begin"
    assert client.sent[0][1][:4] == ("step-1", 0, "acme.send", args_digest({"to": "x"}))
    await ledger.complete("op-key", ToolResult(output={"id": "1"}, untrusted=False))
    await ledger.complete(
        "op-key", ToolResult(error=ToolError(code="github.forbidden"), untrusted=True)
    )
    await ledger.complete_unknown("op-key")
    done = ReconcileOutcome(outcome="done", result=ToolResult(output={"id": "1"}, untrusted=False))
    await ledger.complete_reconciled("op-key", done)
    states = [sent[1][1].state for sent in client.sent[1:]]
    assert states == ["succeeded", "failed", "outcome_unknown", "reconciled"]
    assert client.sent[4][1][1].result == {"id": "1"}
    with pytest.raises(ValueError):
        await ledger.complete_reconciled("op-key", ReconcileOutcome(outcome="not_done"))


def test_outcome_of() -> None:
    failed = outcome_of(
        ToolResult(error=ToolError(code="tool.input_invalid", message="m"), untrusted=False)
    )
    assert (failed.state, failed.error) == (
        "failed",
        {"code": "tool.input_invalid", "message": "m"},
    )


def test_the_digest_matches_the_kernels_by_a_literal_vector() -> None:
    """**This copy of ``args_digest`` had nothing holding it to the kernel's.**

    oaf-box carries its own four lines, and the kernel's docstring says a drift in either copy
    "fails a test rather than silently producing two different digests for one call". That was true
    of the kernel's copy -- it pins a literal -- and **false of this one**: the only test use was
    ``assert client.sent[0] == (..., args_digest({"to": "x"}))``, which compares this function's
    output to itself and passes for any algorithm, drifted or not.

    It stopped being cosmetic with oaf-kernel#266. The digest used to be an identifier each side
    computed and only ever compared to its own earlier value. Now the kernel **verifies**
    ``args_digest(proposed_call.input) == args_digest``, so a drift here would make the orchestrator
    refuse **every** write with "proposed_call does not hash to args_digest" -- total failure, a
    long way from the four lines that caused it.

    The literal is the same one ``oaf-kernel``'s ``tests/contract/test_m09_types.py`` pins, so the
    two copies are now held to one value rather than to each other.
    """
    import pytest

    from oaf_box.agent.client import args_digest

    # **One vector that pins the whole canonical form.** `args_digest({"a": 1})` pinned
    # `separators` and nothing else: a single key cannot be out of order, pure ASCII says nothing
    # about `ensure_ascii=False`, and there is no non-finite value to exercise `allow_nan=False`.
    # Three of the four options drifted free under it. This input carries **two keys out of
    # order**, a **non-ASCII** character and a **nested** value, so its digest fixes all three.
    #
    #   canonical form: {"a":{"b":true,"n":[1,2]},"z":"caf\u00e9"}
    assert args_digest({"z": "caf\u00e9", "a": {"n": [1, 2], "b": True}}) == (
        "271d31d45695c228b76f9006f56b3cd178adcf0d144bb471d6c7aedbfa915f22"
    )
    # And the fourth: a non-finite value is refused rather than encoded as `NaN`, which is not
    # JSON and which two implementations would not agree on.
    with pytest.raises(ValueError):
        args_digest({"x": float("nan")})


async def test_the_library_ledger_sends_the_call_not_only_the_digest() -> None:
    """**The test that would have caught the P1 in the first version of this change.**

    That version added `proposed_call` to the client's signature with a default, and tested it by
    calling the client **directly**. Every production caller still passed four arguments, so the
    field was omitted exactly as before and the tests were green: a capability nothing reaches.

    This drives the library path instead -- `Ledger.begin(...)`, which is what an agent's tool
    call goes through -- and asserts on what the client was handed. The same assertion shape is
    what the executor and diagnostic paths need, and each has its own.
    """
    client = _Client()
    ledger = Ledger(client)  # type: ignore[arg-type]
    pin = ToolPin(
        package=None,
        package_version=None,
        tool_id="acme.send",
        schema_version=3,
        identity_digest=None,
    )
    call = ToolCall(tool_id="acme.send", schema_version=3, input={"to": "x"})
    await ledger.begin("step-1", 0, pin, call)
    kind, sent = client.sent[0]
    assert kind == "begin"
    proposed = sent[-1]
    assert proposed is not None, "the library path still sends only the digest"
    assert proposed.input == {"to": "x"}
    # **The pin's schema_version, not a constant.** M9 and the engine both compare it, and the
    # digest is over the arguments only, so it cannot tell two versions of one call apart.
    assert proposed.schema_version == 3, proposed.schema_version
    # And the digest travels with the call it is the digest of, from one value, so the kernel's
    # check that they agree holds by construction.
    assert sent[3] == args_digest({"to": "x"})
