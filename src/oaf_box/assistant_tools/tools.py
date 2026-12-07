# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The tool catalogue tools: ``tools.find`` and ``tools.describe`` (M05 section 3), and the API
catalogue search ``tools.find`` makes beside the tool search (OpenAgenticFramework#598).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

A tool's name and description were written by its package's publisher, an imported MCP server or
an API description: outside text. Both tools' results are marked untrusted by the executor.
"""

from typing import Any

from ._api import Ctx, Failure, pick

__all__ = ["describe", "find"]


#: What ``tools.find`` keeps of each catalogue entry: enough to choose the operations and send
#: ``apis.request_add`` (its slug and settings revision) without a second read.
_ENTRY_FIELDS = (
    "slug",
    "title",
    "description",
    "server_host",
    "settings_revision",
    "addable_public",
    "addable_with_connection",
    "imports",
)


async def find(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """Matching tools, the general web tools (``with_general``) and, on the first page, the
    catalogue entries that still have operations to add (M15 *Amendments (2026-11-27,
    OpenAgenticFramework#598)* rule 1), in one tool call.

    The catalogue is a second list, never a reason to lose the first: when its step is refused
    (a run whose ``allowed_operations`` does not list ``listApiCatalogue`` yet, or the API being
    unreachable), the tools are still answered and ``catalogue_unavailable`` names the code, so
    the model reads *could not search the catalogue*, never *the catalogue has nothing*."""
    query = pick(args, "q", "source", "effect", "connection_kind", "limit", "cursor")
    answer = await ctx.call("tools.find", query={**query, "with_general": "true"})
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    found = dict(answer.body)
    if "cursor" in args:
        return found
    try:
        listed = await ctx.call("tools.find.catalogue", query=pick(args, "q"))
    except Failure as failure:
        found["catalogue_unavailable"] = failure.code
        return found
    page = listed.body if isinstance(listed.body, dict) else {}
    entries = page.get("items")
    if not isinstance(entries, list):
        raise Failure("tool.output_invalid", "the API answered no catalogue page")
    found["catalogue"] = [
        {k: entry[k] for k in _ENTRY_FIELDS if k in entry}
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("enabled") is True
        and (entry.get("addable_public") or entry.get("addable_with_connection"))
    ]
    return found


async def describe(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """The tool, or one schema version of it when ``schema_version`` is given
    (``tools.describe.version``)."""
    if "schema_version" in args:
        answer = await ctx.call(
            "tools.describe.version",
            path={"tool_id": args["tool_id"], "schema_version": args["schema_version"]},
        )
    else:
        answer = await ctx.call("tools.describe", path={"tool_id": args["tool_id"]})
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    return {"tool": answer.body}
