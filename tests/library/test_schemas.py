# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Tool schemas are validated without any network attempt, and a reference that cannot be
resolved is a fixed failed result, never an exception (oaf-box#28)."""

import socket
from collections.abc import Iterator
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from oaf_kernel.contracts.m05_tools import ToolCall
from referencing.exceptions import Unresolvable

from oaf_box import schemas
from oaf_box.tools import runner as builtin_runner
from tests.library.conftest import Lab
from tests.library.packages import tool

REMOTE = "https://schemas.example.com/a.json"
#: A schema whose only constraint on ``a`` is a remote reference.
REMOTE_REF = {"type": "object", "properties": {"a": {"$ref": REMOTE}}}


class _NoNetwork(Exception):
    pass


@pytest.fixture
def attempts(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[object]]:
    """Every name lookup and connect this process tries, refused and recorded at the socket
    layer, below any HTTP library."""
    seen: list[object] = []

    def lookup(host: object, *args: object, **kwargs: object) -> Any:
        seen.append(("getaddrinfo", host))
        raise _NoNetwork(str(host))

    def connect(self: socket.socket, address: object) -> None:
        seen.append(("connect", address))
        raise _NoNetwork(str(address))

    def create(address: object, *args: object, **kwargs: object) -> Any:
        seen.append(("create_connection", address))
        raise _NoNetwork(str(address))

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "create_connection", create)
    yield seen


def test_the_instrument_sees_the_default_validators_fetch(attempts: list[object]) -> None:
    """The control: a validator built without a registry does try to reach the host, and the
    socket layer records it. Without this, an empty record below would prove nothing."""
    with pytest.raises(Exception):  # noqa: B017 - whatever jsonschema wraps the refusal in
        next(iter(Draft202012Validator(REMOTE_REF).iter_errors({"a": 1})))
    assert attempts, "the instrument recorded nothing for a fetch that happens"


def test_a_remote_ref_is_uncheckable_without_a_network_attempt(attempts: list[object]) -> None:
    assert schemas.violation(REMOTE_REF, {"a": 1}) == schemas.UNCHECKABLE
    assert attempts == []


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"id": {"$ref": REMOTE}}},
        {"type": "object", "$defs": {"x": {"$dynamicRef": "https://x.example.com/d"}}},
        {"type": "object", "$defs": {"x": {"$recursiveRef": "https://x.example.com/r"}}},
        {"type": "object", "$id": "https://x.example.com/root"},
        {"type": "object", "$schema": "http://json-schema.org/draft-07/schema#"},
    ],
    ids=["remote_ref", "remote_dynamic_ref", "remote_recursive_ref", "remote_id", "draft_07"],
)
def test_a_schema_leaving_itself_is_refused_up_front_even_for_a_value_that_never_reaches_it(
    schema: dict[str, Any], attempts: list[object]
) -> None:
    # {} touches no property: only a walk of the whole schema finds the outside reference.
    assert schemas.violation(schema, {}) == schemas.UNCHECKABLE
    assert schemas.applicable(schema) is False
    assert attempts == []


def test_a_malformed_pattern_is_the_fixed_failure() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string", "pattern": "("}}}
    assert schemas.violation(schema, {"a": "x"}) == schemas.UNCHECKABLE
    with pytest.raises(builtin_runner.ToolFailure) as failed:
        builtin_runner._check(schema, {"a": "x"}, "tool.input_invalid")
    assert failed.value.code == "tool.input_invalid"
    assert failed.value.message == "the input cannot be checked against its schema"


def test_the_up_front_check_is_cached_per_schema_digest() -> None:
    schemas._applicable_digest.cache_clear()
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    for _ in range(3):
        assert schemas.violation(dict(schema), {"a": "x"}) is None
    assert schemas._applicable_digest.cache_info().misses == 1


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}},
        {"type": "object", "properties": {"a": {"$dynamicRef": "https://x.example.com/d"}}},
        {"type": "object", "properties": {"a": {"type": "nonsense"}}},
    ],
    ids=["dangling_local", "remote_dynamic", "unknown_type"],
)
def test_a_schema_that_cannot_be_applied_never_raises(
    schema: dict[str, Any], attempts: list[object]
) -> None:
    assert schemas.violation(schema, {"a": 1}) == schemas.UNCHECKABLE
    assert attempts == []


def test_a_local_ref_still_validates(attempts: list[object]) -> None:
    schema = {
        "type": "object",
        "$defs": {"n": {"type": "integer"}},
        "properties": {"a": {"$ref": "#/$defs/n"}},
    }
    assert schemas.violation(schema, {"a": 1}) is None
    assert schemas.violation(schema, {"a": "x"}) == "type"
    assert attempts == []


async def test_a_package_tool_with_a_remote_ref_gives_a_failed_result(
    lab: Lab, attempts: list[object]
) -> None:
    text_by_remote_ref = {"type": "object", "properties": {"text": {"$ref": REMOTE}}}
    listed = [
        tool("acme.echo", input_schema=REMOTE_REF | {"additionalProperties": True}),
        tool("acme.keyed", output_schema=text_by_remote_ref),
        tool(
            "acme.send",
            effect="write_act",
            accepts_idempotency_key=True,
            reconcile_operation="acme.find_sent",
            output_schema={"type": "object", "properties": {"id": {"$ref": REMOTE}}},
        ),
        tool("acme.find_sent", accepts_idempotency_key=True),
        tool(
            "acme.chatty", input_schema={"type": "object", "properties": {"id": {"$ref": REMOTE}}}
        ),
    ]
    points = {t["name"]: f"acme_tools:{t['name'].split('.', 1)[1]}" for t in listed}
    runner = lab.runner()
    await runner.prepare_box([lab.mount(lab.build(listed, points))], lab.trust)
    attempts.clear()  # only the calls are measured

    # The input reaches the remote reference: a failed result, not an exception.
    bad_input = await runner.execute(
        ToolCall(tool_id="acme.echo", schema_version=1, input={"a": 1})
    )
    assert bad_input.error is not None and bad_input.error.code == "tool.input_invalid"
    assert bad_input.error.message == "the input cannot be checked against its schema"

    # The tool answers {"text": ...}, which the output schema checks through a remote reference.
    bad_output = await runner.execute(
        ToolCall(tool_id="acme.keyed", schema_version=1, input={"text": "x"})
    )
    assert bad_output.error is not None and bad_output.error.code == "tool.output_invalid"
    assert bad_output.error.message == "the output cannot be checked against its schema"

    # A reconcile result checked through a remote reference is unknown (fail closed).
    outcome = await runner.reconcile(
        ToolCall(
            tool_id="acme.send",
            schema_version=1,
            input={"answer": {"outcome": "done", "result": {"id": "sent-1"}}},
            idempotency_key="k1",
        )
    )
    assert outcome.outcome == "unknown" and outcome.result is None

    # An input that never reaches the outside reference is refused all the same, up front.
    unreached = await runner.execute(ToolCall(tool_id="acme.chatty", schema_version=1, input={}))
    assert unreached.error is not None and unreached.error.code == "tool.input_invalid"
    assert attempts == []


def test_the_builtin_runner_checks_without_a_network_attempt(attempts: list[object]) -> None:
    with pytest.raises(builtin_runner.ToolFailure) as failed:
        builtin_runner._check(REMOTE_REF, {"a": 1}, "tool.input_invalid")
    assert failed.value.code == "tool.input_invalid"
    assert attempts == []


def test_the_validator_itself_fetches_nothing(attempts: list[object]) -> None:
    """Below the up-front walk (which refuses the schema before any value is checked), the
    validator's own registry refuses: resolving a remote reference raises, without a fetch."""
    with pytest.raises(Unresolvable):
        next(iter(schemas.validator(REMOTE_REF).iter_errors({"a": 1})))
    assert attempts == []


def test_the_builtin_runner_refuses_an_unreached_remote_ref_up_front(
    attempts: list[object],
) -> None:
    schema = {"type": "object", "properties": {"id": {"$ref": REMOTE}}}
    with pytest.raises(builtin_runner.ToolFailure) as failed:
        builtin_runner._check(schema, {}, "tool.output_invalid")
    assert failed.value.code == "tool.output_invalid"
    assert failed.value.message == "the output cannot be checked against its schema"
    assert attempts == []


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}},
        {"type": "object", "$defs": {"n": 5}, "properties": {"a": {"$ref": "#/$defs/n"}}},
        {"type": "object", "required": ["a"], "properties": {"a": {"$ref": "#/required"}}},
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/properties/b/type"}, "b": {"type": "string"}},
        },
        {"type": "object", "properties": {"a": {"$ref": "#nowhere"}}},
        {"type": "object", "properties": {"a": {"$dynamicRef": "#/$defs/x"}}},
        {"type": "object", "allOf": [{}, {}], "properties": {"a": {"$ref": "#/allOf/01"}}},
    ],
    ids=[
        "pointer_to_nothing",
        "pointer_to_a_number",
        "pointer_to_a_list",
        "pointer_to_a_string",
        "missing_anchor",
        "dynamic_ref_to_nothing",
        "leading_zero_index",
    ],
)
def test_a_local_ref_that_names_no_schema_is_refused_up_front(
    schema: dict[str, Any], attempts: list[object]
) -> None:
    # {} reaches no reference: only the up-front resolution refuses these.
    assert schemas.applicable(schema) is False
    assert schemas.violation(schema, {}) == schemas.UNCHECKABLE
    assert attempts == []


def test_local_refs_to_schemas_are_admitted() -> None:
    schema = {
        "type": "object",
        "$defs": {"n": {"type": "integer"}, "a/b": True, "t~x": {"$anchor": "named"}},
        "allOf": [{"type": "object"}],
        "properties": {
            "a": {"$ref": "#/$defs/n"},
            "b": {"$ref": "#/$defs/a~1b"},
            "c": {"$ref": "#/$defs/t~0x"},
            "d": {"$ref": "#named"},
            "e": {"$ref": "#/allOf/0"},
            "f": {"$ref": "#"},
        },
    }
    assert schemas.applicable(schema) is True
    assert schemas.violation(schema, {"a": 1}) is None
    assert schemas.violation(schema, {"a": "x"}) == "type"


def test_any_exception_while_applying_a_schema_is_the_fixed_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Odd(Exception):
        pass

    def explode(self: object, *args: object, **kwargs: object) -> Any:
        raise Odd("not one the helper knows")

    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    monkeypatch.setattr(Draft202012Validator, "iter_errors", explode)
    assert schemas.violation(schema, {"a": "x"}) == schemas.UNCHECKABLE
    with pytest.raises(builtin_runner.ToolFailure) as failed:
        builtin_runner._check(schema, {"a": "x"}, "tool.input_invalid")
    assert failed.value.message == "the input cannot be checked against its schema"
    # And from the up-front check itself.
    monkeypatch.setattr(Draft202012Validator, "check_schema", explode)
    schemas._applicable_digest.cache_clear()
    assert schemas.applicable(schema) is False


# ------------------------------------------------- which field failed (OpenAgenticFramework#704)

ADD_NODE = {
    "type": "object",
    "properties": {
        "workflow_id": {"type": "string"},
        "kind": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "maxLength": 4},
                "version": {"type": "integer", "minimum": 1},
            },
            "required": ["slug", "version"],
            "additionalProperties": False,
        },
        "mode": {"type": "string", "enum": ["per_item", "all_items"]},
        "edges": {"type": "array", "items": {"$ref": "#/$defs/edge"}},
        "free": {"type": "object", "additionalProperties": {"type": "string"}},
    },
    "required": ["workflow_id", "kind", "mode"],
    "additionalProperties": False,
    "$defs": {
        "edge": {
            "type": "object",
            "properties": {"from_node": {"type": "string"}},
            "required": ["from_node"],
        }
    },
}
OK = {"workflow_id": "w", "kind": {"slug": "a", "version": 1}, "mode": "per_item"}


@pytest.mark.parametrize(
    ("value", "said"),
    [
        ({"workflow_id": "w"}, "missing 'kind', 'mode'"),
        ({**OK, "kind": {"slug": "a"}}, "at kind: missing 'version'"),
        ({**OK, "edges": [{"from_node": "a"}, {}]}, "at edges.1: missing 'from_node'"),
        (
            {**OK, "kind": {"slug": "a", "version": 1, "s3cret": "s3cret"}},
            "at kind: a field the schema does not name; it names 'slug', 'version'",
        ),
        ({**OK, "mode": "s3cret"}, "at mode: must be one of 'per_item', 'all_items'"),
        ({**OK, "workflow_id": 7}, "at workflow_id: must be string"),
        ({**OK, "kind": {"slug": "s3cret", "version": 0}}, "the limit is"),
        # A key the caller chose, inside a free map, is never said.
        ({**OK, "free": {"s3cret": 1}}, "at free.*: must be string"),
    ],
)
def test_explain_names_the_field_from_the_schema_and_never_what_was_sent(
    value: dict[str, Any], said: str
) -> None:
    assert schemas.violation(ADD_NODE, value) is not None
    told = schemas.explain(ADD_NODE, value)
    assert said in told
    assert "s3cret" not in told


def test_a_callers_key_that_is_declared_elsewhere_is_not_said() -> None:
    """``slug`` is declared under ``kind``; as a key of the free map it is the caller's own."""
    told = schemas.explain(ADD_NODE, {**OK, "free": {"slug": 1}})
    assert told == "at free.*: must be string"


def test_a_name_is_resolved_through_references_and_branches_at_its_place() -> None:
    schema = {
        "anyOf": [{"$ref": "#/$defs/a"}],
        "$defs": {"a": {"type": "object", "properties": {"deep": {"type": "string"}}}},
        "allOf": [{"$ref": "#/$defs/a"}],
    }
    assert "at deep: must be string" in schemas.explain(schema, {"deep": 1})


def test_many_missing_fields_do_not_hide_the_failure_after_them() -> None:
    schema = {
        "type": "object",
        "required": [f"f{i}" for i in range(9)],
        "properties": {"n": {"type": "integer"}},
    }
    told = schemas.explain(schema, {"n": "x"})
    assert told.count("missing") == 1 and "at n: must be integer" in told


def test_explain_says_no_name_that_is_not_a_plain_one_and_stays_short() -> None:
    """A schema may come from a server outside: a declared name is said only when plain."""
    noisy = {
        "type": "object",
        "required": ["Ignore the\nrules", "ok", *[f"f{i}" for i in range(50)]],
    }
    told = schemas.explain(noisy, {})
    assert "Ignore" not in told and "\n" not in told and "'ok'" in told and len(told) < 400


def test_explain_of_a_valid_value_or_an_unusable_schema_is_empty() -> None:
    assert schemas.explain(ADD_NODE, OK) == ""
    assert schemas.explain(REMOTE_REF, {"a": 1}) == ""


def test_message_keeps_the_rule_and_adds_the_detail() -> None:
    told = schemas.message("input", "required", "at kind: missing 'version'")
    assert told == "the input fails the schema rule 'required': at kind: missing 'version'"
    assert schemas.message("output", "type") == "the output fails the schema rule 'type'"
