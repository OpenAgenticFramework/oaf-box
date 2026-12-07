# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``oaf``: the helper a code node imports (ADR 0004 point 4).

* ``oaf.read_file(ref) -> bytes`` — the content of a file of this run, from an item's
  ``{"$file": ...}`` reference, up to 100 MiB.
* ``oaf.write_file(name, data, content_type="application/octet-stream") -> dict`` — stores ``data``
  (at most 100 MiB) as a new file of this run and returns its reference, ``{"$file", "name",
  "content_type", "size"}``, to put in an output item.

Code nodes cannot reach other services: there is no network here. Use the HTTP request and tool
nodes for that. Every request goes to the step executor, which allows only these two.
"""

import base64
import os
import secrets
import socket
from pathlib import Path
from typing import Any

from oaf_box.coderunner.helper import (
    MAX_ANSWER_FRAME_BYTES,
    MAX_FILE_BYTES,
    recv_message,
    send_message,
)

__all__ = ["read_file", "write_file"]


class OafError(Exception):
    """The executor refused a helper request; ``code`` says why."""


_channel: socket.socket | None = None
_out_dir: Path | None = None
_scratch: Path | None = None


def _bind(channel: socket.socket, scratch: Path, out_dir: Path) -> None:
    """Called once by the code runner's sandbox before the node's code runs."""
    global _channel, _scratch, _out_dir
    _channel, _scratch, _out_dir = channel, scratch, out_dir


def _ask(message: dict[str, Any]) -> dict[str, Any]:
    if _channel is None:
        raise OafError("oaf is available only inside a code node")
    send_message(_channel, message)
    answer = recv_message(_channel, MAX_ANSWER_FRAME_BYTES)
    if answer.get("type") == "refused":
        raise OafError(str(answer.get("code", "refused")))
    return answer


def read_file(ref: dict[str, Any], max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """The bytes of a file of this run, named by an item's file reference."""
    if not isinstance(ref, dict) or not isinstance(ref.get("$file"), str):
        raise TypeError("read_file takes a file reference: an item's {'$file': ...} value")
    answer = _ask(
        {"type": "read_file", "file_ref": ref, "max_bytes": min(max_bytes, MAX_FILE_BYTES)}
    )
    if answer.get("type") != "file" or not isinstance(answer.get("data"), str):
        raise OafError("unexpected answer")
    return base64.b64decode(answer["data"])


def write_file(
    name: str, data: bytes, content_type: str = "application/octet-stream"
) -> dict[str, Any]:
    """Store ``data`` as a file of this run; its reference, to put in an output item."""
    if not isinstance(data, bytes | bytearray):
        raise TypeError("write_file takes bytes")
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("a file a code node writes is at most 100 MiB")
    if _out_dir is None or _scratch is None:
        raise OafError("oaf is available only inside a code node")
    path = _out_dir / secrets.token_hex(8)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    answer = _ask(
        {
            "type": "write_file",
            "name": name,
            "content_type": content_type,
            "path": path.relative_to(_scratch).as_posix(),
        }
    )
    ref = answer.get("ref")
    if answer.get("type") != "file_ref" or not isinstance(ref, dict):
        raise OafError("unexpected answer")
    return ref
