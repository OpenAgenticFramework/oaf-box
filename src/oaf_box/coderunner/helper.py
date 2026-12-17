# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The channel's wire format and the limits every side holds (ADR 0004 point 4; P4S-20).

A message is one JSON object, framed as a 4-byte big-endian length and that many bytes of UTF-8. A
frame longer than ``MAX_FRAME_BYTES`` is never read: the reader stops and the invocation ends. The
same framing is used between the executor and the code runner (the Unix socket on the shared volume)
and between the code runner and each invocation's subprocess (an inherited socket pair).

Messages, and who may send them:

* executor -> code runner: ``run`` ``{code, input, mode, timeout_s}``; answers ``file`` ``{data}``
  (the bytes of a ``read_file``, base64), ``file_ref`` ``{ref}`` (the ``FileRef`` of a
  ``write_file``) and ``refused`` ``{code}``. The executor is trusted by the code side, so these may
  be as large as a file (``MAX_ANSWER_FRAME_BYTES``).
* code side -> executor: ``read_file`` ``{file_ref, max_bytes}``, ``write_file`` ``{name,
  content_type, path}`` (a file the code wrote under ``out/``), ``result`` ``{value, log}`` and
  ``error`` ``{kind, traceback, log}``, plus ``exception_type`` on a ``code_error`` the code raised
  (``KNOWN_EXCEPTION_TYPES``). **Nothing else**: the executor closes the invocation on any other
  message (``CODE_SIDE_MESSAGES``).
"""

import builtins
import hashlib
import hmac
import importlib
import json
import re
import secrets
import socket
import struct
import time
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

__all__ = [
    "CHANNEL_SECRET_FILE",
    "CODE_SIDE_MESSAGES",
    "CODE_UID",
    "ERROR_KINDS",
    "EXCEPTION_TYPE_MAX_LENGTH",
    "EXCEPTION_TYPE_MODULES",
    "EXCEPTION_TYPE_NAMES",
    "EXCEPTION_TYPE_PATTERN",
    "EXECUTOR_UID",
    "KNOWN_EXCEPTION_TYPES",
    "MAX_ANSWER_FRAME_BYTES",
    "MAX_FILE_BYTES",
    "MAX_FRAME_BYTES",
    "MAX_LOG_BYTES",
    "MAX_OUTPUT_BYTES",
    "MAX_TRACEBACK_BYTES",
    "RLIMIT_AS_BYTES",
    "RLIMIT_FSIZE_BYTES",
    "SCRATCH_DIR",
    "SOCKET_NAME",
    "ChannelClosed",
    "ChannelSecretMissing",
    "FrameTooLarge",
    "is_exception_type",
    "new_nonce",
    "proof",
    "proof_matches",
    "read_secret",
    "recv_message",
    "send_message",
]

#: The two fixed users of the workflow image (P4S-20).
EXECUTOR_UID = 10001
CODE_UID = 10002
#: The shared scratch volume and the socket the code runner creates on it.
SCRATCH_DIR = "/scratch"
SOCKET_NAME = "run/code.sock"
#: The per-box channel secret, written by M10 into each container's own tmpfs (never the shared
#: volume): the executor keeps reading its copy; the code runner reads its copy once at start and
#: removes it, before any user code runs.
CHANNEL_SECRET_FILE = "/run/oaf/channel_secret"
#: Per invocation (ADR 0004 point 5; P4S-20).
RLIMIT_AS_BYTES = 512 * 1024 * 1024
RLIMIT_FSIZE_BYTES = 100 * 1024 * 1024
#: A file the code reads or writes through the helper.
MAX_FILE_BYTES = 100 * 1024 * 1024
#: The 10 MB output rule (6.8): a larger result must be written as a file reference.
MAX_OUTPUT_BYTES = 10 * 1024 * 1024
#: What ``print`` may send to the node's log per invocation; the rest is cut with a marker.
MAX_LOG_BYTES = 64 * 1024
#: An invocation's traceback, as the node's log shows it.
MAX_TRACEBACK_BYTES = 32 * 1024
#: A frame from the code side holds at most a result, its log and the envelope.
MAX_FRAME_BYTES = MAX_OUTPUT_BYTES + MAX_LOG_BYTES + MAX_TRACEBACK_BYTES + 64 * 1024
#: A frame from the executor: a ``run`` (items up to the output rule) or a file, base64.
MAX_ANSWER_FRAME_BYTES = (MAX_FILE_BYTES * 4) // 3 + 1024 * 1024

CODE_SIDE_MESSAGES = frozenset({"read_file", "write_file", "result", "error"})
#: ``error.kind``: what failed, each mapped to its step error by the executor.
ERROR_KINDS = frozenset({"code_error", "timeout", "process_limit", "output_too_large"})
#: ``error.exception_type``, which the executor passes on as ``StepError.details["exception_type"]``
#: of a ``step.code_error`` (oaf-kernel#52): the class name of the exception the code raised, never
#: its message or traceback. The same rule as the kernel's ``STEP_EXCEPTION_TYPE_PATTERN`` and
#: ``STEP_EXCEPTION_TYPE_MAX_LENGTH``, kept here because the code side runs on the standard library.
EXCEPTION_TYPE_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$"
EXCEPTION_TYPE_MAX_LENGTH = 128
_EXCEPTION_TYPE = re.compile(EXCEPTION_TYPE_PATTERN)
#: Besides the built-ins, the standard-library modules whose exception classes may be named: cheap
#: to import, and what code over items commonly raises from.
EXCEPTION_TYPE_MODULES = (
    "binascii",
    "csv",
    "decimal",
    "json.decoder",
    "re",
    "statistics",
    "struct",
    "zlib",
)

_LENGTH = struct.Struct(">I")


def is_exception_type(value: object) -> bool:
    """Whether ``value`` may be an ``error.exception_type``: a string of at most
    ``EXCEPTION_TYPE_MAX_LENGTH`` characters matching ``EXCEPTION_TYPE_PATTERN``."""
    return (
        isinstance(value, str)
        and len(value) <= EXCEPTION_TYPE_MAX_LENGTH
        and _EXCEPTION_TYPE.fullmatch(value) is not None
    )


def _known_exception_types() -> dict[type[BaseException], str]:
    known: dict[type[BaseException], str] = {}
    for value in vars(builtins).values():
        if isinstance(value, type) and issubclass(value, BaseException):
            known.setdefault(value, value.__qualname__)
    for module_name in EXCEPTION_TYPE_MODULES:
        for value in vars(importlib.import_module(module_name)).values():
            if isinstance(value, type) and issubclass(value, BaseException):
                known.setdefault(value, f"{value.__module__}.{value.__qualname__}")
    return {cls: name for cls, name in known.items() if is_exception_type(name)}


#: The only exception classes an ``exception_type`` may name, each by the name it had when this
#: module loaded, before any code ran: the built-ins bare (``KeyError``), the classes of
#: ``EXCEPTION_TYPE_MODULES`` module-qualified (``json.decoder.JSONDecodeError``). Never a class
#: the code defines or a third-party one: code can build a class under any name, a secret included,
#: so such a class is named by its first base in this table (the sandbox's ``exception_type``).
KNOWN_EXCEPTION_TYPES: Mapping[type[BaseException], str] = MappingProxyType(
    _known_exception_types()
)
#: What the executor accepts as ``exception_type``. The code side can send any message on its
#: channel, so the executor holds this list itself and drops a name not on it.
EXCEPTION_TYPE_NAMES = frozenset(KNOWN_EXCEPTION_TYPES.values())


class ChannelClosed(Exception):
    """The other side closed the connection, or sent something that is not a message."""


class ChannelSecretMissing(Exception):
    """No usable channel secret: neither side talks without one."""


class FrameTooLarge(ChannelClosed):
    """A frame announced more than ``MAX_FRAME_BYTES``; none of it was read."""


def _recv_exactly(sock: socket.socket, size: int, deadline: float | None) -> bytes:
    """``size`` bytes, every ``recv`` bounded by what is left of ``deadline`` (a monotonic time):
    a frame dripped one byte at a time still ends at the deadline (``TimeoutError``)."""
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("the frame did not arrive in time")
            sock.settimeout(left)
        chunk = sock.recv(min(remaining, 1 << 20))
        if not chunk:
            raise ChannelClosed("the channel closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_message(
    sock: socket.socket, message: dict[str, Any], max_bytes: int = MAX_FRAME_BYTES
) -> None:
    data = json.dumps(message, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    if len(data) > max_bytes:
        raise FrameTooLarge("a message is larger than a frame may be")
    sock.sendall(_LENGTH.pack(len(data)) + data)


def recv_message(
    sock: socket.socket, max_bytes: int = MAX_FRAME_BYTES, deadline: float | None = None
) -> dict[str, Any]:
    """One message; ``FrameTooLarge`` before reading a body over ``max_bytes``; ``ChannelClosed``
    for anything that is not one JSON object with a string ``type``; ``TimeoutError`` when the
    whole frame has not arrived by ``deadline`` (a ``time.monotonic()`` value)."""
    (size,) = _LENGTH.unpack(_recv_exactly(sock, _LENGTH.size, deadline))
    if size > max_bytes:
        raise FrameTooLarge("a frame is larger than allowed")
    try:
        message = json.loads(_recv_exactly(sock, size, deadline))
    except ValueError:
        raise ChannelClosed("a frame is not JSON") from None
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        raise ChannelClosed("a frame is not a message")
    return message


# ---------------------------------------------------------------------- the mutual handshake


def read_secret(path: Path) -> bytes:
    """The per-box channel secret M10 writes for both containers (``CHANNEL_SECRET_FILE``): at
    least 32 bytes. ``ChannelSecretMissing`` when there is none: the channel fails closed."""
    try:
        data = path.read_bytes().strip()
    except OSError:
        raise ChannelSecretMissing("no channel secret") from None
    if len(data) < 32:
        raise ChannelSecretMissing("the channel secret is too short")
    return data


def proof(secret: bytes, role: str, executor_nonce: str, runner_nonce: str) -> str:
    """What ``role`` (``executor`` or ``runner``) shows it holds the secret, bound to both nonces of
    this connection, so a proof seen once proves nothing on another."""
    message = f"oaf-code-channel/1|{role}|{executor_nonce}|{runner_nonce}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def new_nonce() -> str:
    return secrets.token_hex(16)


def proof_matches(expected: str, given: object) -> bool:
    return isinstance(given, str) and hmac.compare_digest(expected, given)
