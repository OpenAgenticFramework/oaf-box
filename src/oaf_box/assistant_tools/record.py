# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``assistant.record_change``: the reference to a change, sent after the change succeeded (R19).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

Called by every changing tool, **never by the model**: it is not in the package manifest, so the
engine cannot offer it as a tool. It sends only the forward call's reference (``request_id``,
operation, target, revision after) and never a reversing call; M15 derives the reversal itself
from the audit entry of that call, and refuses (``assistant.change_not_recorded``) a reference
that does not describe a call this run made.

A record that fails never turns the change into a failure: the change was made, and a tool that
reported it failed would invite the model to make it again. The tool's output says what became of
the record instead, as ``status``: ``recorded``, ``not_recorded`` (with M15's code), or
``unknown`` when the record call got no answer (a timeout after it may have reached M15).
"""

from typing import Any

from ._api import RECORD_STEP, Answer, Ctx, Failure, OutcomeUnknown

__all__ = ["record_change"]


async def record_change(
    ctx: Ctx,
    forward: Answer,
    *,
    operation_id: str,
    target_kind: str,
    target_id: str,
    revision_after: int,
) -> dict[str, Any]:
    """Record ``forward`` (the changing call's answer): ``{"status", "recorded", ...}`` with the
    change's id and whether it is undoable when M15 recorded it, else the code it answered."""
    if not forward.request_id:
        # No reference to the call: nothing M15 could check, so nothing is sent.
        return _not_recorded("assistant.change_not_recorded")
    try:
        answer = await ctx.call(
            RECORD_STEP,
            path={"conversation_id": ctx.conversation_id},
            body={
                "request_id": forward.request_id,
                "operation_id": operation_id,
                "target_kind": target_kind,
                "target_id": target_id,
                "revision_after": revision_after,
            },
        )
    except OutcomeUnknown:
        # The draft write succeeded; only the record's outcome is unknown. Never a failure.
        return {"status": "unknown", "recorded": False}
    except Failure as failure:
        return _not_recorded(failure.code)
    body = answer.body if isinstance(answer.body, dict) else {}
    change_id = body.get("id")
    if not isinstance(change_id, str):
        return _not_recorded("assistant.change_not_recorded")
    return {
        "status": "recorded",
        "recorded": True,
        "change_id": change_id,
        "undoable": body.get("undoable") is True,
    }


def _not_recorded(code: str) -> dict[str, Any]:
    return {"status": "not_recorded", "recorded": False, "code": code}
