# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The web API tools: ``apis.describe`` and ``apis.request_add`` (M15 *Amendments (2026-11-27,
OpenAgenticFramework#598)*, part B rules 2 to 5).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

``apis.describe`` reads one catalogue entry: its operations, which need a connection, and the
connection kinds it accepts. ``apis.request_add`` follows the two-call protocol of the other
request tools. Call 1 creates an ``assistant_change`` confirming ``importApiFromCatalogue`` on
target kind ``api_catalogue_entry``, id the slug, at the entry's settings revision as the model
read it, and carries the import it asks for (``catalogue_import``: the operations, the connection
and the agent or workflow it is for), from which M5 renders the card and the content hash (R26).
Call 2, with the action's id, reads the action back and, once it is approved, imports with
``approved_action_id``.

What the person approved is bound by M5, not here: the confirmed import recomputes the content
hash from its own body, so a call 2 naming other operations, another connection or another target
is ``pending_action.changed_since_approval`` and imports nothing. Unlike the draft tools, an
action already used is still sent: M5 answers a retry of the same request with the import the
lost answer carried (M05 B3), and anything else with ``pending_action.already_used``.

**The assistant never imports a description** from a URL or a file (rule 5): only a catalogue
entry, by slug. There is no step here that reaches ``createOpenApiImport``.
"""

from typing import Any

from ._api import CALL_AGAIN, Ctx, Failure, approved_by, as_dict, pick

__all__ = ["CATALOGUE_TARGET", "IMPORT_OPERATION", "describe", "request_add"]

#: M09's ``CATALOGUE_TARGET_KIND`` and the one operation it confirms.
CATALOGUE_TARGET = "api_catalogue_entry"
IMPORT_OPERATION = "importApiFromCatalogue"


async def describe(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    answer = await ctx.call("apis.describe", path={"slug": args["slug"]})
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    return {"entry": answer.body}


def _import(args: dict[str, Any]) -> dict[str, Any]:
    """The import the request names, as ``catalogue_import`` and the confirmed body carry it:
    the operations in the order given, with a repeated key dropped, and the connection and
    target only when named."""
    operations = list(dict.fromkeys(args["operations"]))
    return {"operations": operations, **pick(args, "connection_id", "for_target_id")}


async def request_add(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    slug = args["slug"]
    wanted = _import(args)
    action_id = args.get("action_id")
    if action_id is None:
        revision = args.get("settings_revision")
        if not isinstance(revision, int) or revision < 1:
            raise Failure(
                "tool.input_invalid",
                "settings_revision is required: send the entry's settings_revision as "
                "tools.find or apis.describe answered it",
            )
        uses = (
            f"through connection {wanted['connection_id']}"
            if "connection_id" in wanted
            else "with no connection: public data only"
        )
        target = f" for {wanted['for_target_id']}" if "for_target_id" in wanted else ""
        description = args.get("reason") or (
            f"Add {len(wanted['operations'])} operation(s) of the {slug} API{target}, {uses}."
        )
        created = as_dict(
            (
                await ctx.call(
                    "apis.request_add",
                    body={
                        "kind": "assistant_change",
                        "run_id": ctx.run_id,
                        "subject": f"Add an API: {slug}",
                        "description": description,
                        "confirms": {
                            "operation_id": IMPORT_OPERATION,
                            "target_kind": CATALOGUE_TARGET,
                            "target_id": slug,
                            "revision": revision,
                        },
                        "catalogue_import": wanted,
                    },
                )
            ).body
        )
        created_id = created.get("id")
        if not isinstance(created_id, str) or not created_id:
            raise Failure("tool.output_invalid", "the API answered no pending action")
        if created.get("status") == "approved":
            # Approved at creation (the workspace's Act without asking, or this build's first-build
            # waiver for a public read-only import; OpenAgenticFramework#611): nothing waits.
            who = approved_by(created)
            return {
                "status": "approved",
                "action_id": created_id,
                "approved_by": who["approved_by"],
                "note": f"{who['note']} {CALL_AGAIN}",
            }
        return {"status": "waiting_for_approval", "action_id": created_id}

    action = as_dict(
        (await ctx.call("apis.request_add.status", path={"action_id": action_id})).body
    )
    confirms = as_dict(action.get("confirms"))
    ours = (
        action.get("id") == action_id
        and action.get("kind") == "assistant_change"
        and confirms.get("operation_id") == IMPORT_OPERATION
        and confirms.get("target_kind") == CATALOGUE_TARGET
        and confirms.get("target_id") == slug
        # Made by this run exactly: an action naming no run (or another) is never used.
        and action.get("created_by_run") == ctx.run_id
    )
    if not ours:
        raise Failure("tool.input_invalid", "that pending action does not confirm this request")
    status = action.get("status")
    if status == "open":
        return {"status": "waiting_for_approval", "action_id": action_id}
    if status != "approved":
        return {"status": status if isinstance(status, str) else "rejected"}
    answer = await ctx.call(
        "apis.request_add.confirmed",
        path={"slug": slug},
        body={**wanted, "approved_action_id": action_id},
    )
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    return {
        "status": "done",
        "action_id": action_id,
        "result": answer.body,
        **approved_by(action),
    }
