# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""One code-node invocation, in a fresh subprocess (ADR 0004 points 1 and 5).

The code runner starts ``python -I -m oaf_box.coderunner.sandbox <fd>`` for every invocation, with
an empty environment, a private temporary directory as its working directory, its own session, and
``RLIMIT_AS``, ``RLIMIT_CPU`` and ``RLIMIT_FSIZE`` already set (``limits``). ``<fd>`` is its end of
a socket pair to the code runner. This module then:

1. reads the job (``code``, ``mode``, ``input``, ``scratch``, ``out_dir``);
2. makes ``import oaf`` the helper bound to this channel;
3. runs the code and calls ``run(item)`` (``per_item``: a dict, a list of dicts or ``None``) or
   ``run(items)`` (``all_items``: a list of dicts);
4. sends ``result`` ``{value, log}`` or ``error`` ``{kind, traceback, log}`` and exits. A
   ``code_error`` the code raised also carries ``exception_type``, the name of the exception's
   class or of its first built-in or standard-library base (``exception_type``), never its message.

``print`` goes to the node's log, bounded (``MAX_LOG_BYTES``). A result larger than the 10 MB output
rule is ``output_too_large``. "Cannot create a process or thread" anywhere in the failure is
``process_limit``. Nothing is carried to the next invocation: the next one is a new process.
"""

import contextlib
import errno
import io
import json
import os
import resource
import socket
import sys
import traceback
from pathlib import Path
from typing import Any

from oaf_box.coderunner.helper import (
    KNOWN_EXCEPTION_TYPES,
    MAX_ANSWER_FRAME_BYTES,
    MAX_LOG_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_TRACEBACK_BYTES,
    RLIMIT_AS_BYTES,
    RLIMIT_FSIZE_BYTES,
    recv_message,
    send_message,
)

__all__ = ["CODE_FILENAME", "exception_type", "limits", "main", "process_limit_hit"]

CODE_FILENAME = "<code node>"


def limits(timeout_s: int) -> None:
    """The per-invocation limits, set in the child before it runs Python (``preexec_fn``)."""
    os.setsid()
    resource.setrlimit(resource.RLIMIT_AS, (RLIMIT_AS_BYTES, RLIMIT_AS_BYTES))
    # The soft limit sends SIGXCPU, which the runner reads as the timeout; the hard one, a second
    # later, is SIGKILL for a process that catches it.
    resource.setrlimit(resource.RLIMIT_CPU, (timeout_s, timeout_s + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (RLIMIT_FSIZE_BYTES, RLIMIT_FSIZE_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


class _Log(io.TextIOBase):
    """``print`` into a bounded buffer: past ``MAX_LOG_BYTES`` the rest is dropped and marked."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.size = 0
        self.cut = False

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if self.cut:
            return len(text)  # past the bound nothing more is kept, not even an empty part
        room = MAX_LOG_BYTES - self.size
        data = text.encode("utf-8", "replace")
        if len(data) > room:
            data = data[: max(0, room)]
            self.cut = True
        self.parts.append(data.decode("utf-8", "ignore"))
        self.size += len(data)
        return len(text)

    def text(self) -> str:
        return "".join(self.parts) + ("\n[log cut]" if self.cut else "")


def _bounded(text: str) -> str:
    """A traceback within ``MAX_TRACEBACK_BYTES``, its end kept (where the error is)."""
    data = text.encode("utf-8", "replace")
    if len(data) <= MAX_TRACEBACK_BYTES:
        return text
    return "[cut]\n" + data[-(MAX_TRACEBACK_BYTES - 16) :].decode("utf-8", "ignore")


def process_limit_hit(failure: BaseException) -> bool:
    """True when the failure, or one it came from, is the system refusing a process or thread."""
    seen: set[int] = set()
    current: BaseException | None = failure
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, BlockingIOError) or (
            isinstance(current, OSError) and current.errno == errno.EAGAIN
        ):
            return True
        if isinstance(current, RuntimeError) and "can't start new thread" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


def exception_type(failure: BaseException) -> str | None:
    """The name of ``failure``'s class, or of its first base, in ``KNOWN_EXCEPTION_TYPES``
    (``KeyError``, ``json.decoder.JSONDecodeError``): a class the code defines, under whatever
    name, is named by the built-in it derives from (``class ParseError(ValueError)`` is
    ``ValueError``). Only the class is read: never the message, the arguments or the traceback."""
    try:
        for cls in type(failure).__mro__:
            name = KNOWN_EXCEPTION_TYPES.get(cls)
            if name is not None:
                return name
    except Exception:  # noqa: BLE001 - a class the code built to fail here is named by nothing
        return None
    return None


def _check(value: Any, mode: str) -> str | None:
    """Why ``value`` is not what ``run`` must return, or ``None``."""
    if mode == "all_items":
        if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
            return "run(items) must return a list of dicts"
        return None
    if value is None or isinstance(value, dict):
        return None
    if isinstance(value, list) and all(isinstance(v, dict) for v in value):
        return None
    return "run(item) must return a dict, a list of dicts or None"


def _run(job: dict[str, Any], log: _Log) -> dict[str, Any]:
    namespace: dict[str, Any] = {"__name__": "__code_node__"}
    try:
        exec(compile(job["code"], CODE_FILENAME, "exec"), namespace)  # noqa: S102 - the point
        run = namespace.get("run")
        if not callable(run):
            return {"type": "error", "kind": "code_error", "traceback": "the code defines no run()"}
        value = run(job["input"])
    except BaseException as failure:  # noqa: BLE001 - every failure of user code is the node's
        raised = exception_type(failure)
        if isinstance(failure, SystemExit | KeyboardInterrupt) and not isinstance(
            failure, Exception
        ):
            failure = RuntimeError(f"the code raised {type(failure).__name__}")
        if process_limit_hit(failure):
            return {
                "type": "error",
                "kind": "process_limit",
                "traceback": _bounded(traceback.format_exc(limit=20)),
            }
        error = {
            "type": "error",
            "kind": "code_error",
            "traceback": _bounded(traceback.format_exc(limit=20)),
        }
        if raised is not None:
            error["exception_type"] = raised
        return error
    wrong = _check(value, job["mode"])
    if wrong is not None:
        return {"type": "error", "kind": "code_error", "traceback": wrong}
    try:
        size = len(
            json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        )
    except (TypeError, ValueError):
        return {
            "type": "error",
            "kind": "code_error",
            "traceback": "run() returned a value that is not JSON",
        }
    if size > MAX_OUTPUT_BYTES:
        return {
            "type": "error",
            "kind": "output_too_large",
            "traceback": "the output is over 10 MB",
        }
    return {"type": "result", "value": value}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    # When the container is out of memory, this process and its children go before the code runner,
    # which is PID 1: its end takes the container with it. Not in ``limits``: the runner is not
    # dumpable, so its child cannot write this file until it has run Python.
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")
    channel = socket.socket(fileno=int(args[0]))
    job = recv_message(channel, MAX_ANSWER_FRAME_BYTES)
    import oaf_box.oaf as helper

    helper._bind(channel, Path(job["scratch"]), Path(job["out_dir"]))
    sys.modules["oaf"] = helper
    log = _Log()
    sys.stdout = sys.stderr = log
    message = _run(job, log)
    message["log"] = log.text()
    try:
        send_message(channel, message)
    except BaseException:  # noqa: BLE001 - nothing left to report to; the runner sees the exit
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
