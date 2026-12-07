# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The connection tools: ``connections.list`` and ``connections.request_setup`` (M05 section 3; M15
rule 5; phase 3 Gaps 7).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

**Connecting an account is never a call the assistant makes** (rule 5): there is no
``createConnection`` among its operations. ``connections.request_setup`` creates a ``form``
pending action for the run naming the connection kind (Gaps 7): the build pauses, the UI shows M05's
connection set-up inline, and the person approves (connected) or rejects. Called again with the
action's id, the tool reads the answer back (``connections.request_setup.status``); it never
answers it. The kind is named in the action's ``form_schema`` as ``x-oaf-connection-kind`` and in
its subject.

**What the list says about who may use a connection** (OpenAgenticFramework#754). M05 answers
``may_assign`` for the **caller**, and the caller here is the assistant's run credential, which may
never assign (M05 #671 item 7): measured live, the assistant read that ``false`` as the person's
and told an admin they could not assign a connection they then assigned. So ``may_assign`` is
dropped from every connection, and a restricted one carries ``who_may_use``: fixed text saying
only assigned agents and workflows may use it and where a person assigns it.

**The whole answer goes through an allowlist** (oaf-box#122). What reaches the model is rebuilt
from the fields named below, at every level: the page (``PAGE_FIELDS``), each connection
(``CONNECTION_FIELDS``, with ``SETTINGS_FIELDS`` and ``LIMIT_FIELDS`` inside it) or connection kind
(``KIND_FIELDS``). A field not named is dropped, so a field M05 adds later reaches the model only
once it is named here, and ``may_assign`` is never named. Each named field has an explicit type
(and, where M05 states one, its enum or id pattern); a value that does not satisfy it (``"true"``
for a boolean, an object for a string) is dropped too. A body whose ``items`` is not a list,
or an item that is not an object, is refused ``tool.output_invalid``, never forwarded. The output
schema in ``oaf-extension.json`` is ``OUTPUT_SCHEMA``, built from the same fragments, and a test
holds the two equal.
"""

import re
from typing import Any

from ._api import Ctx, Failure, as_dict, pick

__all__ = [
    "CONNECTION_FIELDS",
    "CONNECTION_KIND_KEY",
    "KIND_FIELDS",
    "LIMIT_FIELDS",
    "OUTPUT_SCHEMA",
    "PAGE_FIELDS",
    "SETTINGS_FIELDS",
    "WHO_MAY_USE",
    "list_connections",
    "request_setup",
]

#: Where the requested connection kind is named in the form's schema.
CONNECTION_KIND_KEY = "x-oaf-connection-kind"

#: Where a person assigns a restricted connection, as the screens name it (oaf-ui).
WHERE_TO_ASSIGN = "Connections → Services → the connection's Settings → Who may use this"
#: Said on every restricted connection the list answers, in place of the run's ``may_assign``.
WHO_MAY_USE = (
    "Restricted: only the agents and workflows a person has assigned it to may use it. "
    "You cannot assign it, and you cannot see what the person may do. Its creator or a "
    f"workspace admin assigns it in {WHERE_TO_ASSIGN}."
)

# ---------------------------------------------------------------- the allowlist
#
# Each field is a JSON-schema fragment with an explicit type. The handler keeps a value only if it
# satisfies its fragment (``_kept``), and ``OUTPUT_SCHEMA`` is built from the same fragments, so the
# manifest's output schema and what the handler keeps are one definition (a test holds the
# manifest equal to ``OUTPUT_SCHEMA``).

_ID = r"^[a-z]{2,5}_[0-9a-f]{32}$"
_STR: dict[str, Any] = {"type": "string", "minLength": 1, "maxLength": 2000}
_BOOL: dict[str, Any] = {"type": "boolean"}
_NSTR: dict[str, Any] = {"type": ["string", "null"], "maxLength": 2000}
_TIME: dict[str, Any] = {"type": "string", "format": "date-time", "maxLength": 40}
_NTIME: dict[str, Any] = {"type": ["string", "null"], "format": "date-time", "maxLength": 40}
_STRS: dict[str, Any] = {"type": "array", "items": _STR, "maxItems": 200}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "additionalProperties": False}


#: M05 ``ConnectionSettings``, ``ConnectionLimit``, ``Connection`` and ``ConnectionKind`` as the
#: public API answers them (oaf-api ``openapi/v1.json``), less ``may_assign``: the run
#: credential's, never the person's.
SETTINGS_FIELDS: dict[str, Any] = dict.fromkeys(
    ("base_url", "header_name", "imap_host", "repository", "smtp_host"), _NSTR
)
LIMIT_FIELDS: dict[str, Any] = {"method": _STR, "path": _STR, "query_keys": _STRS}
CONNECTION_FIELDS: dict[str, Any] = {
    "id": {"type": "string", "pattern": r"^conn_[0-9a-f]{32}$"},
    "name": _STR,
    "kind": _STR,
    "status": {"type": "string", "enum": ["ok", "needs_attention", "untested"]},
    "settings": _object(SETTINGS_FIELDS),
    "secret_hosts": _STRS,
    "enters_box": _BOOL,
    "last_tested_at": _NTIME,
    "last_used_at": _NTIME,
    "created_by": {"type": "string", "pattern": _ID},
    "created_at": _TIME,
    "assignment_required": _BOOL,
    "allows_imported_operations": _BOOL,
    "limits": {"type": "array", "items": _object(LIMIT_FIELDS), "maxItems": 200},
    "who_may_use": {"type": "string", "enum": [WHO_MAY_USE]},
}
KIND_FIELDS: dict[str, Any] = {
    "kind": _STR,
    "auth_method": {
        "type": "string",
        "enum": ["api_key", "oauth", "basic", "ssh_key", "aws_key_pair"],
    },
    "secret_fields": _STRS,
    "settings": _STRS,
    "secret_hosts": _STRS,
    "hosts_from": _STRS,
    "delivery": {"type": "string", "enum": ["brokered", "injected"]},
    "mintable": _BOOL,
    "can_enter_box": _BOOL,
    "setup_needed": {
        "type": "array",
        "items": {"type": "string", "enum": ["oauth_app", "public_https_address", "mail_route"]},
        "maxItems": 10,
    },
}
#: The page around the items; ``items`` is rebuilt separately, by mode.
PAGE_FIELDS: dict[str, Any] = {
    "items": {
        "type": "array",
        "items": {"anyOf": [_object(CONNECTION_FIELDS), _object(KIND_FIELDS)]},
    },
    "next_cursor": _NSTR,
}
OUTPUT_SCHEMA: dict[str, Any] = {**_object(PAGE_FIELDS), "required": ["items"]}

_TYPES: dict[str, Any] = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def _kept(value: Any, schema: dict[str, Any]) -> tuple[bool, Any]:
    """``(True, value)`` rebuilt to ``schema``, or ``(False, None)`` when it does not satisfy it:
    the type, and an ``enum``, ``pattern``, ``maxLength`` or ``maxItems`` the fragment states."""
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict):
            return False, None
        return True, _only(value, schema["properties"])
    if kind == "array":
        if not isinstance(value, list) or len(value) > schema.get("maxItems", len(value)):
            return False, None
        kept = [_kept(v, schema["items"]) for v in value]
        if not all(ok for ok, _ in kept):
            return False, None
        return True, [v for _, v in kept]
    kinds = kind if isinstance(kind, list) else [kind]
    if not any(_TYPES[k](value) for k in kinds):
        return False, None
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 1 << 30):
            return False, None
        if "pattern" in schema and re.fullmatch(schema["pattern"], value) is None:
            return False, None
    if "enum" in schema and value not in schema["enum"]:
        return False, None
    return True, value


def _only(obj: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for name, schema in fields.items():
        if name in obj:
            ok, value = _kept(obj[name], schema)
            if ok:
                out[name] = value
    return out


def _for_the_person(item: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    shown = _only({k: v for k, v in item.items() if k != "who_may_use"}, fields)
    if fields is CONNECTION_FIELDS and shown.get("assignment_required") is True:
        shown["who_may_use"] = WHO_MAY_USE
    return shown


async def list_connections(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """The tenant's connections, or the connection kinds it can set up when ``kinds`` is true
    (``connections.list.kinds``). Only the fields named above are answered, at every level; M05
    sends no secret in a connection, and this function does not rely on that for what it
    forwards."""
    if args.get("kinds") is True:
        answer = await ctx.call("connections.list.kinds", query=pick(args, "limit", "cursor"))
        shape = KIND_FIELDS
    else:
        answer = await ctx.call(
            "connections.list", query=pick(args, "kind", "status", "limit", "cursor")
        )
        shape = CONNECTION_FIELDS
    if not isinstance(answer.body, dict):
        raise Failure("tool.output_invalid", "the API answered no object")
    items = answer.body.get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise Failure("tool.output_invalid", "the API answered no list of objects")
    page = _only({k: v for k, v in answer.body.items() if k != "items"}, {"next_cursor": _NSTR})
    return {**page, "items": [_for_the_person(item, shape) for item in items]}


async def request_setup(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    kind = args["connection_kind"]
    action_id = args.get("action_id")
    if action_id is None:
        created = await ctx.call(
            "connections.request_setup",
            body={
                "kind": "form",
                "run_id": ctx.run_id,
                "subject": f"Connect an account: {kind}",
                "description": args.get("reason") or f"The assistant needs a {kind} connection.",
                "form_schema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                    CONNECTION_KIND_KEY: kind,
                },
            },
        )
        body = created.body if isinstance(created.body, dict) else {}
        if not isinstance(body.get("id"), str):
            raise Failure("tool.output_invalid", "the API answered no pending action")
        return {"status": "waiting_for_person", "action_id": body["id"]}
    answer = await ctx.call("connections.request_setup.status", path={"action_id": action_id})
    action = as_dict(answer.body)
    schema = as_dict(action.get("form_schema"))
    ours = (
        action.get("id") == action_id
        and action.get("kind") == "form"
        and schema.get(CONNECTION_KIND_KEY) == kind
        and action.get("created_by_run") in (None, ctx.run_id)
    )
    if not ours:
        raise Failure("tool.input_invalid", "that pending action does not request this connection")
    status = action.get("status")
    if status == "open":
        return {"status": "waiting_for_person", "action_id": action_id}
    if status == "approved":
        return {"status": "connected", "action_id": action_id}
    return {"status": status if isinstance(status, str) else "rejected", "action_id": action_id}
