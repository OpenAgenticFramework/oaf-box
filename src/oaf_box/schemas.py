# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Validating a value against a tool schema in the box, without ever fetching anything.

``jsonschema``'s validators, built without a registry, **retrieve** a remote ``$ref`` (measured:
jsonschema 4.26 calls ``urllib.request.urlopen``), and when that fails they raise. A box must
neither reach out from its own process nor turn a validation into an exception (repo rules 3 and
9), so every tool schema in this package is validated through ``validator(schema)``: a 2020-12
validator over ``NO_RETRIEVAL``, a registry whose ``retrieve`` refuses. A reference is resolved
inside the schema or not at all.

Before any value is validated, ``applicable(schema)`` checks the **whole** schema once (cached
per digest): a reference that leaves the schema refuses it even when no value would reach it.

``violation(schema, value)`` is the one check the tool runners use: ``None`` when the value is
valid, else the name of the rule that failed, or ``UNCHECKABLE`` when the schema cannot be applied
(a reference that does not resolve, a schema too deep or malformed). It never raises for a schema
or a value, and never names a key or value, which may be outside content or hold a secret.

``explain(schema, value)`` says **which field** failed, for the message (OpenAgenticFramework#704: a
model told only "fails the schema rule 'required'" sends the same call again). Every name it says is
one **the schema itself declares**, and only a plain one: a key or a value the caller sent is never
in it.
"""

import hashlib
import json
import re
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping
from functools import lru_cache
from itertools import islice
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, UnknownType
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource, Unresolvable

__all__ = [
    "DIALECT",
    "NO_RETRIEVAL",
    "UNCHECKABLE",
    "UNCHECKABLE_ERRORS",
    "applicable",
    "explain",
    "message",
    "validator",
    "violation",
]

#: What ``violation`` answers when the schema itself cannot be applied.
UNCHECKABLE = "uncheckable"
#: What applying a schema can raise when the schema, not the value, is at fault: a reference
#: that does not resolve (jsonschema wraps it in an ``Unresolvable``), nesting past the recursion
#: limit, or a malformed schema. Documentation of what is expected: ``violation``, ``applicable``
#: and the built-in runner catch **every** exception as the last line of defence.
UNCHECKABLE_ERRORS: tuple[type[BaseException], ...] = (
    Unresolvable,
    RecursionError,
    SchemaError,
    UnknownType,
    TypeError,
    ValueError,
    re.error,
)
#: The one ``$schema`` admitted: the dialect every validator here applies.
DIALECT = "https://json-schema.org/draft/2020-12/schema"
#: The deepest a schema may nest.
MAX_DEPTH = 64
_REFERENCE_KEYWORDS = frozenset({"$ref", "$dynamicRef", "$recursiveRef"})


def _refuse_retrieval(uri: str) -> Resource[Any]:
    raise NoSuchResource(ref=uri)  # type: ignore[call-arg]


#: The registry every tool schema is validated with: its ``retrieve`` refuses, so no URI a schema
#: names is ever looked up.
NO_RETRIEVAL: Registry[Any] = Registry(retrieve=_refuse_retrieval)  # type: ignore[call-arg]


def validator(schema: Mapping[str, Any]) -> Draft202012Validator:
    """A 2020-12 validator for ``schema``, over ``NO_RETRIEVAL``."""
    return Draft202012Validator(schema, registry=NO_RETRIEVAL)


def _local(value: Any, refs: list[str], anchors: dict[str, Any], depth: int = 0) -> bool:
    """No keyword points outside the schema: ``$ref``, ``$dynamicRef`` and ``$recursiveRef`` only
    as a local ``#…`` pointer, ``$id`` only as a ``#…`` anchor, ``$schema`` only ``DIALECT``; the
    nesting bounded. Every reference found goes into ``refs`` and every ``$anchor`` and
    ``$dynamicAnchor`` into ``anchors``. A ``$ref`` key inside data (an ``enum`` value, say) is read
    the same way: fail closed."""
    if depth > MAX_DEPTH:
        return False
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _REFERENCE_KEYWORDS or key == "$id":
                if not (isinstance(item, str) and item.startswith("#")):
                    return False
                if key in _REFERENCE_KEYWORDS:
                    refs.append(item)
            if key in ("$anchor", "$dynamicAnchor") and isinstance(item, str):
                anchors.setdefault(item, value)
            if key == "$schema" and item != DIALECT:
                return False
            if not _local(item, refs, anchors, depth + 1):
                return False
    elif isinstance(value, list):
        return all(_local(item, refs, anchors, depth + 1) for item in value)
    return True


_MISSING = object()
_INDEX = re.compile(r"0|[1-9][0-9]*")


def _target(schema: Any, ref: str, anchors: Mapping[str, Any]) -> Any:
    """What a local reference names inside ``schema``: ``#`` the root, ``#/a/b`` a JSON pointer
    (``~1`` for ``/``, ``~0`` for ``~``, percent-decoded first), ``#name`` an anchor; ``_MISSING``
    when it names nothing."""
    fragment = urllib.parse.unquote(ref[1:])
    if fragment == "":
        return schema
    if not fragment.startswith("/"):
        return anchors.get(fragment, _MISSING)
    node = schema
    for token in fragment[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and _INDEX.fullmatch(token) and int(token) < len(node):
            node = node[int(token)]
        else:
            return _MISSING
    return node


@lru_cache(maxsize=1024)
def _applicable_digest(digest: str, text: str) -> bool:
    del digest  # the cache key; ``text`` is what is checked
    try:
        schema = json.loads(text)
        refs: list[str] = []
        anchors: dict[str, Any] = {}
        if not isinstance(schema, dict) or not _local(schema, refs, anchors):
            return False
        Draft202012Validator.check_schema(schema)
        # Every local reference names a schema in this document: an object or a boolean.
        return all(isinstance(_target(schema, ref, anchors), dict | bool) for ref in refs)
    except Exception:  # noqa: BLE001 - the last line: a schema that breaks the check is refused
        return False


def applicable(schema: Any) -> bool:
    """Whether ``schema`` can be applied here at all, decided **up front** over the whole schema
    (not only the parts a value reaches): every reference local, no outside ``$id``, no other
    dialect, bounded nesting, and valid against the 2020-12 metaschema (which also refuses a
    malformed ``pattern``). Cached per schema digest."""
    try:
        text = json.dumps(schema, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return _applicable_digest(hashlib.sha256(text.encode()).hexdigest(), text)
    except Exception:  # noqa: BLE001 - never an escape from the check
        return False


def violation(schema: Mapping[str, Any] | Draft202012Validator, value: Any) -> str | None:
    """``None`` when ``value`` is valid against ``schema``; else the failed rule's name, or
    ``UNCHECKABLE`` when the schema cannot be applied (``applicable``, checked first, or an error
    while validating). Never raises, never fetches."""
    checker = schema if isinstance(schema, Draft202012Validator) else validator(schema)
    if not applicable(checker.schema):
        return UNCHECKABLE
    try:
        error = next(iter(checker.iter_errors(value)), None)
        return None if error is None else str(error.validator)
    except Exception:  # noqa: BLE001 - the last line: applying a schema never raises out of here
        return UNCHECKABLE


#: A name this module may say: a plain identifier. A schema can come from an MCP server or an API
#: description, so a declared name that is anything else (a sentence, a line break) is not said.
_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$.-]{0,63}")
#: What stands for a name that may not be said.
_UNNAMED = "*"
#: At most this many failures are read, this many of them said, and this many names listed in one.
MAX_READ = 200
MAX_EXPLAINED = 5
MAX_NAMES = 20
#: How many references and branches are followed for one place.
MAX_STEPS = 8
#: The rules whose own value is a number, which is said with the rule's failure.
_BOUNDS = frozenset(
    {
        "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength",
        "maxLength", "minItems", "maxItems", "minProperties", "maxProperties", "minContains",
        "maxContains",
    }
)  # fmt: skip
_TYPES = frozenset({"string", "number", "integer", "boolean", "array", "object", "null"})


def _steps(node: Any, root: Any, depth: int = 0) -> Iterator[Mapping[str, Any]]:
    """``node`` and every schema applied to the same value: its local references and its
    combinators' branches."""
    if depth > MAX_STEPS or not isinstance(node, dict):
        return
    yield node
    for key in ("$ref", "$dynamicRef"):
        ref = node.get(key)
        if isinstance(ref, str) and (ref == "#" or ref.startswith("#/")):
            yield from _steps(_target(root, ref, {}), root, depth + 1)
    for key in ("allOf", "anyOf", "oneOf"):
        for branch in node.get(key) or ():
            yield from _steps(branch, root, depth + 1)
    for key in ("then", "else"):
        yield from _steps(node.get(key), root, depth + 1)


def _where(root: Any, path: Iterable[Any]) -> str:
    """The path as it may be said: an index, or a property **the schema declares at that place**.
    Any other key is the caller's own, in a free map, and is ``*``, as is everything under it that
    no schema was found for."""
    said: list[str] = []
    here: list[Any] = [root]
    for part in path:
        steps = [s for node in here for s in _steps(node, root)]
        if isinstance(part, int):
            said.append(str(part))
            here = []
            for step in steps:
                prefix = step.get("prefixItems")
                if isinstance(prefix, list) and part < len(prefix):
                    here.append(prefix[part])
                else:
                    here.append(step.get("items"))
            continue
        named = [
            step["properties"][part]
            for step in steps
            if isinstance(step.get("properties"), dict) and part in step["properties"]
        ]
        if named:
            said.append(part if _NAME.fullmatch(part) else _UNNAMED)
            here = named
        else:
            said.append(_UNNAMED)
            here = [step.get("additionalProperties") for step in steps]
            here += [
                sub
                for step in steps
                if isinstance(step.get("patternProperties"), dict)
                for sub in step["patternProperties"].values()
            ]
    return ".".join(said)


def _said(names: Any) -> str:
    """Declared names, quoted and bounded; a name that is not plain is left out."""
    plain = [n for n in names if isinstance(n, str) and _NAME.fullmatch(n)]
    listed = ", ".join(f"'{n}'" for n in plain[:MAX_NAMES])
    return listed + (", ..." if len(plain) > MAX_NAMES else "")


def _why(rule: str, limit: Any, instance: Any, schema: Any) -> str:
    """What the rule wanted, from the schema only."""
    if rule == "required" and isinstance(limit, list) and isinstance(instance, dict):
        missing = _said(n for n in limit if n not in instance)
        return f"missing {missing}" if missing else ""
    if rule in ("additionalProperties", "unevaluatedProperties") and isinstance(schema, dict):
        allowed = _said(schema.get("properties") or {})
        return "a field the schema does not name" + (f"; it names {allowed}" if allowed else "")
    if rule == "type":
        kinds = [limit] if isinstance(limit, str) else limit
        if isinstance(kinds, list):
            wanted = " or ".join(k for k in kinds if k in _TYPES)
            return f"must be {wanted}" if wanted else ""
    if rule == "enum" and isinstance(limit, list):
        listed = _said(limit)
        return f"must be one of {listed}" if listed else ""
    if rule in _BOUNDS and isinstance(limit, int | float) and not isinstance(limit, bool):
        return f"the limit is {limit}"
    return ""


def explain(schema: Mapping[str, Any] | Draft202012Validator, value: Any) -> str:
    """Where ``value`` fails ``schema`` and what was wanted there, for up to ``MAX_EXPLAINED``
    failures: ``at kind: missing 'version'``. Empty when there is nothing it may say. Only names the
    schema declares are said, so a key or a value the caller sent never is. Never raises."""
    checker = schema if isinstance(schema, Draft202012Validator) else validator(schema)
    if not applicable(checker.schema):
        return ""
    try:
        found: list[str] = []
        for error in islice(checker.iter_errors(value), MAX_READ):
            where = _where(checker.schema, error.absolute_path)
            why = (
                _why(str(error.validator), error.validator_value, error.instance, error.schema)
                or f"fails '{error.validator}'"
            )
            line = f"at {where}: {why}" if where else why
            # One failure per missing field says the same line: the limit counts what is said.
            if line not in found:
                found.append(line)
            if len(found) == MAX_EXPLAINED:
                break
        return "; ".join(found)
    except Exception:  # noqa: BLE001 - the last line: an explanation never raises out of here
        return ""


def message(side: str, rule: str, detail: str = "") -> str:
    """The text of a schema failure: the side (``input`` or ``output``), the rule, and for an input
    ``detail`` (``explain``'s answer, which names only what the schema declares)."""
    if rule == UNCHECKABLE:
        return f"the {side} cannot be checked against its schema"
    said = f"the {side} fails the schema rule '{rule}'"
    return f"{said}: {detail}" if detail else said
