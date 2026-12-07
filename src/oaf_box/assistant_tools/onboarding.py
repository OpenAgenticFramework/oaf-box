# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The onboarding tools: ``onboarding.ask`` and ``onboarding.save_profile`` (M15 rule 3; Gaps 7).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

``onboarding.ask`` is called each time the assistant asks the wizard a question: it saves the
profile with ``question_asked: true``, which M15 counts. M15, not the box, enforces the limit: the
sixth is ``assistant.onboarding_question_limit`` and writes nothing. ``onboarding.save_profile``
saves answers (or ``skipped``) without counting a question, and with them the one
``suggestion`` of what the person should build first (M15, amended 2026-11-27,
OpenAgenticFramework#569): ``{kind: agent | workflow, title, request}``, which Home offers with
**Build this**. Only ``save_profile`` carries it: a question counted is not the end of the wizard,
and M15 refuses a suggestion on one. Both write the profile of the conversation's own user only:
M15 finds it from the run's credential.
"""

from typing import Any

from ._api import Ctx, Failure, pick

__all__ = ["ANSWERS", "ask", "save_profile"]

#: The profile answers both tools may carry (``saveOnboardingProfile``).
ANSWERS = ("user_type", "technical_level", "goals")


async def ask(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    body = pick(args, *ANSWERS)
    body["question_asked"] = True
    return {"profile": await _save(ctx, "onboarding.ask", body)}


async def save_profile(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    body = pick(args, *ANSWERS, "skipped", "suggestion")
    return {"profile": await _save(ctx, "onboarding.save_profile", body)}


async def _save(ctx: Ctx, step: str, body: dict[str, Any]) -> dict[str, Any]:
    answer = await ctx.call(step, body=body)
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no profile")
    return answer.body
