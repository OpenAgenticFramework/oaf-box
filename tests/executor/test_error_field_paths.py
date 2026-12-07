# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A validation refusal says which fields it named (oaf-box, after the 22 Nov hunt).

**What this is for.** The platform's HTTP validation handler answers ``request.validation`` with
``details={"errors": [...]}``. An engine maps that code to ``engine.llm_error`` and writes the code
alone, so three live assistant builds failed saying ``the model call failed: request.validation``
and three sessions could not say which field: the api logged no 422, the broker logs nothing, and a
box is removed with its run.

**These tests drive the printer, not only the helper.** The first version of this file asserted on
``error_field_paths`` alone, so the control that matters -- no value ever reaches the output -- was
testing a function whose result nobody had yet formatted. A review round caught it. The value could
have reached the log through the format string and every test here would still have passed.
"""

from typing import Any

import httpx
import pytest

from oaf_box.agent.client import error_field_paths
from oaf_box.agent.errors import Refused

PLANTED = "sk-or-v1-PLANTEDSECRET"


def _printed(capsys: pytest.CaptureFixture[str], details: Any, status: int = 400) -> str:
    """Drive the real refusal path and return what it printed on stderr."""
    from oaf_box.agent import client as mod

    envelope = {"error": {"code": "request.validation", "details": details}}
    response = httpx.Response(
        status, json=envelope, request=httpx.Request("POST", "https://api.invalid/v1/agents")
    )

    class Bare:
        _stop = staticmethod(lambda exc: exc)

    with pytest.raises(Refused):
        mod.BoxClient._answer(Bare(), response)  # type: ignore[arg-type]
    return capsys.readouterr().err


def test_the_printed_line_names_the_fields_and_the_route(
    capsys: pytest.CaptureFixture[str],
) -> None:
    err = _printed(capsys, {"errors": [{"loc": ["body", "specialisation"]}]})
    assert "body/specialisation" in err, err
    assert "POST /v1/agents" in err, err
    assert "request.validation (400)" in err, err


def test_the_value_never_reaches_the_printed_line(capsys: pytest.CaptureFixture[str]) -> None:
    """**The control that matters**, and it must run through the formatting.

    pydantic renders the offending value into ``msg`` and ``input`` *is* the value. This would fail
    if the printer ever formatted an entry's ``msg``, ``input`` or ``ctx``.
    """
    err = _printed(
        capsys,
        {
            "errors": [
                {
                    "loc": ["body", "key"],
                    "msg": f"Input should be a valid string [input_value='{PLANTED}']",
                    "input": PLANTED,
                    "ctx": {"expected": PLANTED},
                }
            ]
        },
    )
    assert "body/key" in err, err
    assert PLANTED not in err, err
    assert "PLANTED" not in err, err


def test_a_refusal_with_no_details_still_prints_and_says_so(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The shape that started the hunt: silence here is what cost three sessions a night."""
    err = _printed(capsys, None)
    assert "no fields" in err, err
    assert "request.validation" in err, err


def test_a_response_with_no_recorded_request_does_not_crash(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """httpx raises ``RuntimeError`` reading ``.request`` when it was never set.

    A diagnostic that raises on the error path replaces a real refusal with a crash.
    """
    from oaf_box.agent import client as mod

    response = httpx.Response(400, json={"error": {"code": "request.validation"}})

    class Bare:
        _stop = staticmethod(lambda exc: exc)

    with pytest.raises(Refused):
        mod.BoxClient._answer(Bare(), response)  # type: ignore[arg-type]
    assert "an unrecorded request" in capsys.readouterr().err


def test_an_index_in_the_path_is_kept() -> None:
    """It says WHICH entry of a list, and an index is a number nobody chose."""
    assert error_field_paths({"errors": [{"loc": ["body", "tools", 2, "id"]}]}) == (
        ("body/tools/2/id",),
        0,
        False,
    )


def test_unreadable_entries_are_counted_separately_from_paths() -> None:
    """A count folded into the list as text is indistinguishable from a path."""
    paths, unreadable, opaque = error_field_paths(
        {"errors": [{"loc": ["body", "ok"]}, {"loc": []}, {"msg": "no loc"}]}
    )
    assert paths == ("body/ok",)
    assert unreadable == 2
    assert opaque is False


@pytest.mark.parametrize(
    "loc",
    [
        ["body", {"nested": "thing"}],
        "body/already/a/string",
        ["body", True],
        ["body", 10**200],
        ["body", None],
    ],
)
def test_a_loc_that_cannot_be_read_safely_is_unreadable(loc: Any) -> None:
    """Rather than ``str()`` of a dict, a str decomposed into characters, or an enormous number.

    ``True`` is an ``int`` subclass and would print as ``True`` beside real indexes.
    """
    assert error_field_paths({"errors": [{"loc": loc}]}) == ((), 1, False)


@pytest.mark.parametrize(
    "details", [None, {}, {"errors": None}, {"errors": "not a list"}, {"field": "schema"}, 7, []]
)
def test_a_refusal_that_names_no_fields_yields_nothing(details: Any) -> None:
    """Including the schema shape, which carries ``field`` rather than ``errors``."""
    assert error_field_paths(details) == ((), 0, False)


def test_a_hostile_mapping_at_either_level_does_not_become_the_failure() -> None:
    class Hostile(dict[str, Any]):
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("planted")

    # Opening `details` failed, which is a different fact from an entry being unreadable --
    # `response.json()` yields plain dicts, so this is belt and braces, but it must not claim
    # to have read an entry it never saw.
    assert error_field_paths(Hostile()) == ((), 0, True)
    paths, unreadable, opaque = error_field_paths({"errors": [Hostile(), {"loc": ["body", "ok"]}]})
    assert paths == ("body/ok",)
    assert unreadable == 1
    assert opaque is False


def test_a_loc_whose_iteration_raises_does_not_become_the_failure() -> None:
    class Angry(list[Any]):
        def __iter__(self) -> Any:
            raise RuntimeError("planted")

    assert error_field_paths({"errors": [{"loc": Angry([1, 2])}]}) == ((), 1, False)


def test_a_path_it_read_is_never_reported_as_unreadable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """**The helper does not cap.** Calling the thirteenth readable path "unreadable" would be a
    false statement about the refusal, and the first version of this test asserted exactly that.

    The display cap lives at the print site, which says "not shown" in its own words.
    """
    paths, unreadable, opaque = error_field_paths(
        {"errors": [{"loc": ["body", f"f{i}"]} for i in range(20)]}
    )
    assert len(paths) == 20
    assert unreadable == 0
    assert opaque is False

    err = _printed(capsys, {"errors": [{"loc": ["body", f"f{i}"]} for i in range(20)]})
    assert "+8 more not shown" in err, err
    assert "unreadable" not in err, err


def test_the_three_facts_are_reported_in_different_words(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """More than fits, an entry that could not be read, and a `details` that could not be opened."""
    err = _printed(capsys, {"errors": [{"loc": ["body", "ok"]}, {"loc": []}]})
    assert "body/ok" in err and "+1 unreadable" in err, err
    assert "not shown" not in err, err
