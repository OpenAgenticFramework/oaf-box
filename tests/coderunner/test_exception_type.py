# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A failed code step names the exception class it raised, and nothing of its message
(oaf-kernel#52): ``StepError.details["exception_type"]`` on a ``step.code_error`` only. Only a
built-in or listed standard-library class is ever named: a class the code defines is named by its
first such base, since code can give a class any name, a secret included."""

import json
from typing import Any

import pytest

from oaf_box.coderunner.helper import (
    EXCEPTION_TYPE_MAX_LENGTH,
    EXCEPTION_TYPE_NAMES,
    EXCEPTION_TYPE_PATTERN,
    KNOWN_EXCEPTION_TYPES,
    is_exception_type,
)
from oaf_box.coderunner.sandbox import exception_type
from tests.coderunner.conftest import Runner
from tests.coderunner.test_sandbox import _run_code
from tests.executor.conftest import Lab

SECRET = "s3cr3t-value-from-the-item"


def _everything(error: Any) -> str:
    return json.dumps(error.model_dump(mode="json"))


def test_the_rule_is_the_kernel_s() -> None:
    """The same pattern and bound as oaf-kernel's ``STEP_EXCEPTION_TYPE_*`` (oaf-kernel#52)."""
    assert EXCEPTION_TYPE_PATTERN == r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$"
    assert EXCEPTION_TYPE_MAX_LENGTH == 128


@pytest.mark.parametrize(
    "value",
    ["KeyError", "json.decoder.JSONDecodeError", "_Private", "E" * 128, "a.b_1.C"],
)
def test_valid_exception_types(value: str) -> None:
    assert is_exception_type(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "E" * 129,
        "KeyError: 'x'",
        "KeyError\n",
        "1Error",
        "a..b",
        ".a",
        "a.",
        "run.<locals>.Bad",
        "Érror",
        None,
        1,
        ["KeyError"],
    ],
)
def test_invalid_exception_types(value: object) -> None:
    assert not is_exception_type(value)


def test_the_known_classes_are_built_ins_and_listed_modules_only() -> None:
    assert KNOWN_EXCEPTION_TYPES[KeyError] == "KeyError"
    assert KNOWN_EXCEPTION_TYPES[json.JSONDecodeError] == "json.decoder.JSONDecodeError"
    assert KNOWN_EXCEPTION_TYPES[BaseException] == "BaseException"
    assert all(is_exception_type(name) for name in EXCEPTION_TYPE_NAMES)
    assert all(
        "." not in name
        or name.split(".")[0]
        in {"binascii", "_csv", "decimal", "json", "re", "statistics", "struct", "zlib"}
        for name in EXCEPTION_TYPE_NAMES
    )


def test_exception_type_reads_the_class_only() -> None:
    assert exception_type(KeyError(SECRET)) == "KeyError"
    with pytest.raises(ValueError) as raised:
        json.loads("not json")
    assert exception_type(raised.value) == "json.decoder.JSONDecodeError"

    class sk_live_abc123(LookupError):  # noqa: N801 - a secret as a class name
        pass

    assert exception_type(sk_live_abc123(SECRET)) == "LookupError"
    lookalike = type("JSONDecodeError", (Exception,), {"__module__": "json.decoder"})
    assert exception_type(lookalike(SECRET)) == "Exception"


async def test_a_failing_code_step_names_its_exception_and_never_its_message(
    lab: Lab, runner: Runner
) -> None:
    source = (
        "def run(item):\n"
        "    if item['n'] == 1:\n"
        "        raise KeyError(item['secret'])\n"
        "    return {'n': item['n']}\n"
    )
    result = await _run_code(lab, runner, source, [{"n": 0}, {"n": 1, "secret": SECRET}])
    assert result.outputs["main"] == [{"n": 0}]
    [error] = result.item_errors
    assert (error.code, error.item_index) == ("step.code_error", 1)
    assert error.details == {"exception_type": "KeyError"}
    assert SECRET not in _everything(error)
    assert "Traceback" not in _everything(error)
    assert "secret" not in _everything(error)
    # The traceback, with the message, stays in the node's log.
    lines = [e.payload["line"] for e in lab.api.received if e.type == "run.log.appended"]
    assert any(SECRET in line for line in lines)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "import json\ndef run(item):\n    return json.loads('{bad')\n",
            "json.decoder.JSONDecodeError",
        ),
        (
            "class sk_live_abc123(ValueError):\n    pass\n"
            "def run(item):\n    raise sk_live_abc123('" + SECRET + "')\n",
            "ValueError",
        ),
        (
            "import builtins\n"
            "class sk_live_abc123(Exception):\n    pass\n"
            "builtins.sk_live_abc123 = sk_live_abc123\n"
            "def run(item):\n    raise sk_live_abc123()\n",
            "Exception",
        ),
        ("import sys\ndef run(item):\n    sys.exit('" + SECRET + "')\n", "SystemExit"),
        ("raise ValueError('" + SECRET + "')\ndef run(item):\n    return item\n", "ValueError"),
    ],
    ids=[
        "module-qualified",
        "defined-by-the-code",
        "planted-in-builtins",
        "system-exit",
        "at-import",
    ],
)
async def test_the_exception_type_of_each_kind_of_raise(
    lab: Lab, runner: Runner, source: str, expected: str
) -> None:
    result = await _run_code(lab, runner, source, [{}])
    [error] = result.item_errors
    assert error.code == "step.code_error"
    assert error.details == {"exception_type": expected}
    assert SECRET not in _everything(error)


async def test_all_items_mode_carries_it_on_the_step_error(lab: Lab, runner: Runner) -> None:
    source = "def run(items):\n    return items[0]['missing']\n"
    result = await _run_code(lab, runner, source, [{"a": 1}], mode="all_items")
    assert result.error is not None and result.error.code == "step.code_error"
    assert result.error.details == {"exception_type": "KeyError"}
    assert "missing" not in _everything(result.error)


@pytest.mark.parametrize(
    ("source", "mode"),
    [
        ("x = 1\n", "per_item"),  # no run()
        ("def run(item):\n    return 'not an item'\n", "per_item"),  # wrong return type
        ("def run(item):\n    return {'x': float('nan')}\n", "per_item"),  # not JSON
        ("def run(items):\n    return {'x': 1}\n", "all_items"),  # wrong return type
    ],
    ids=["no-run", "return-type", "not-json", "all-items-return-type"],
)
async def test_a_code_error_with_no_exception_omits_the_key(
    lab: Lab, runner: Runner, source: str, mode: str
) -> None:
    result = await _run_code(lab, runner, source, [{}], mode=mode)
    error = result.error if mode == "all_items" else result.item_errors[0]
    assert error is not None and error.code == "step.code_error"
    assert "exception_type" not in error.details


async def test_other_codes_never_carry_it(lab: Lab, runner: Runner) -> None:
    source = "def run(item):\n    while True:\n        pass\n"
    result = await _run_code(lab, runner, source, [{}], timeout_s=1)
    [error] = result.item_errors
    assert error.code == "step.timeout"
    assert "exception_type" not in error.details


async def test_a_forged_name_from_the_code_side_is_dropped(lab: Lab, runner: Runner) -> None:
    """The code shares its process with the channel and can send its own ``error``: a name not
    in the executor's list never reaches the step error."""
    source = (
        "import oaf, json, struct\n"
        "def run(item):\n"
        "    message = {'type': 'error', 'kind': 'code_error', 'traceback': '', 'log': '',\n"
        "               'exception_type': 'sk_live_abc123'}\n"
        "    data = json.dumps(message).encode()\n"
        "    oaf._channel.sendall(struct.pack('>I', len(data)) + data)\n"
        "    import time\n"
        "    time.sleep(5)\n"
    )
    result = await _run_code(lab, runner, source, [{}], timeout_s=10)
    [error] = result.item_errors
    assert error.code == "step.code_error"
    assert "exception_type" not in error.details
    assert "sk_live" not in _everything(error)
