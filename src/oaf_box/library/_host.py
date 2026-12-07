# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Runs one package tool call inside the package's own venv. **Standard library only.**

``BoxToolRunner`` starts this file as ``<venv>/bin/python -I _host.py``: isolated mode, so neither
the environment's ``PYTHON*`` settings, the user's site directory nor this file's own directory
reach ``sys.path``; only the venv's installed distributions do.

The request is one JSON object on stdin: ``{"tool": <name>, "input": {...}, "kwargs": {...}}``.
The answer is one JSON object written to the original stdout, which the tool cannot write to
(``sys.stdout`` and file descriptor 1 point at ``/dev/null`` while it runs):

* ``{"output": <the tool's return value>}``;
* ``{"error": {"code": <code>, "message": <text>}}`` when the tool raises an exception carrying an
  ``oaf_error_code`` attribute, the one way a tool reports a failure it means;
* ``{"error": {"code": "platform.internal"}}`` for anything else it raises, without the
  exception's text, which may name a path or hold a value;
* ``{"error": {"code": "tool.output_invalid"}}`` when the return value is not JSON.

The tool is the ``oaf.tools`` entry point named ``tool``, called as ``tool(input, **kwargs)``;
``kwargs`` holds ``oaf_idempotency_key`` only for a tool that accepts one (ADR 0002 rule 8).
"""

import json
import os
import sys
from importlib.metadata import entry_points

_MESSAGE_CHARS = 1000


def main() -> int:
    answer = os.fdopen(os.dup(1), "w", encoding="utf-8")
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - for the process's life
    request = json.loads(sys.stdin.read())
    found = list(entry_points(group="oaf.tools", name=request["tool"]))
    if len(found) != 1:
        payload: dict[str, object] = {"error": {"code": "tool.not_found"}}
    else:
        try:
            output = found[0].load()(request["input"], **request["kwargs"])
            payload = {"output": output}
        except Exception as exc:  # noqa: BLE001 - every failure becomes an answer
            code = getattr(exc, "oaf_error_code", None)
            if isinstance(code, str) and code:
                payload = {"error": {"code": code, "message": str(exc)[:_MESSAGE_CHARS]}}
            else:
                payload = {"error": {"code": "platform.internal"}}
    try:
        text = json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError):
        text = json.dumps({"error": {"code": "tool.output_invalid"}})
    answer.write(text)
    answer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
