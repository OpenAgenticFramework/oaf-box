# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A thin client of M9's operation ledger for the library's callers (M05 section 2; M09).

The library itself writes no ledger row and decides no approval: an engine or the step executor
calls ``begin`` before a ``write_act`` tool call, follows the ``LedgerDecision`` M9 answers (repo
rule 6), and reports the outcome with ``complete``. The idempotency key is M9's, read from the
decision and passed on as ``ToolCall.idempotency_key``; nothing here picks one.
"""

from oaf_kernel.contracts.m05_tools import ReconcileOutcome, ToolCall, ToolResult
from oaf_kernel.contracts.m09_orchestrator import (
    LedgerDecision,
    OperationOutcome,
    ProposedCall,
    ToolPin,
)

from oaf_box.agent.client import BoxClient, args_digest

__all__ = ["Ledger", "outcome_of"]


def outcome_of(result: ToolResult) -> OperationOutcome:
    """A tool result as the ledger records it: ``succeeded`` with the output, or ``failed`` with
    the error's code and message (which hold no secret, M05 ``ToolError``), or ``outcome_unknown``
    when the runner says it could not establish the outcome (``ToolResult.outcome_unknown``, never
    the message: OpenAgenticFramework#629)."""
    if result.outcome_unknown:
        return OperationOutcome(state="outcome_unknown")
    if result.error is not None:
        return OperationOutcome(state="failed", error=result.error.model_dump(mode="json"))
    return OperationOutcome(state="succeeded", result=result.output)


class Ledger:
    """``beginOperation`` and ``completeOperation`` for one run, through the box's API client."""

    def __init__(self, client: BoxClient) -> None:
        self._client = client

    async def begin(
        self, step_id: str, item_index: int, pin: ToolPin, call: ToolCall
    ) -> LedgerDecision:
        """Record the intent of ``call``; M9 answers what to do and with which key.

        The call itself travels too (oaf-orchestrator#135), so M9 can serve it back to the box that
        replaces this one rather than its model being asked to propose it again. The digest and the
        call come from **one** value, `call.input`, which is what makes the kernel's check that they
        agree hold by construction.
        """
        return await self._client.begin_operation(
            step_id,
            item_index,
            pin,
            args_digest(call.input),
            ProposedCall(schema_version=pin.schema_version, input=dict(call.input)),
        )

    async def complete(self, key: str, result: ToolResult) -> None:
        await self._client.complete_operation(key, outcome_of(result))

    async def complete_unknown(self, key: str) -> None:
        """The call may or may not have taken effect (a timeout, a lost answer)."""
        await self._client.complete_operation(key, OperationOutcome(state="outcome_unknown"))

    async def complete_reconciled(self, key: str, outcome: ReconcileOutcome) -> None:
        """A reconcile found the effect (``done``): record its result. ``not_done`` and
        ``unknown`` are not outcomes to record; the caller follows M9's next decision."""
        if outcome.result is None or outcome.result.outcome_unknown:
            raise ValueError("only a done reconcile carries a result to record")
        recorded = outcome_of(outcome.result)
        await self._client.complete_operation(
            key, recorded.model_copy(update={"state": "reconciled"})
        )
