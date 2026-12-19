# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The executor's end of the code-node channel (ADR 0004 point 4; P4-4c).

The executor **connects** to the code runner's socket and listens on nothing. Before connecting it
checks that the socket path and every directory on the way are not symlinks and that the socket is
owned by the code user, and after connecting it checks the peer's credentials (``SO_PEERCRED``): the
other end is a process of the code user, whatever was swapped in between.

Everything from the code side is untrusted. Per invocation the executor accepts exactly
``read_file``, ``write_file``, ``result`` and ``error`` (``CODE_SIDE_MESSAGES``); anything else, a
frame over its bound, or a malformed message closes the connection and the invocation fails.

* ``read_file`` ``{file_ref, max_bytes}``: the file's bytes, read from M18 with the run token and
  bounded by ``max_bytes`` (at most 100 MiB). M18 answers only for this run's files.
* ``write_file`` ``{name, content_type, path}``: ``path`` is read from the shared volume with
  ``open_beneath``: relative, no ``..``, no symlink in any component (``O_NOFOLLOW`` per component,
  the per-component form of ``openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)``), a regular file with
  one link, at most 100 MiB; then stored as a run file, and its ``FileRef`` answered.
* ``result`` / ``error``: the invocation's end.

The executor also bounds the whole invocation in time (``timeout_s`` plus ``GRACE_S``), in case the
code runner, which the code can tamper with, never answers.
"""

import asyncio
import base64
import os
import socket
import stat
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oaf_kernel.contracts.m09_orchestrator import port_inline_bytes

from oaf_box.agent.client import BoxClient, FileTooLarge
from oaf_box.agent.errors import Refused, Unreachable
from oaf_box.coderunner.helper import (
    CHANNEL_SECRET_FILE,
    CODE_SIDE_MESSAGES,
    CODE_UID,
    ERROR_KINDS,
    EXCEPTION_TYPE_NAMES,
    MAX_ANSWER_FRAME_BYTES,
    MAX_FILE_BYTES,
    MAX_FRAME_BYTES,
    MAX_LOG_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_TRACEBACK_BYTES,
    SCRATCH_DIR,
    SOCKET_NAME,
    ChannelClosed,
    ChannelSecretMissing,
    FrameTooLarge,
    is_exception_type,
    new_nonce,
    proof,
    proof_matches,
    read_secret,
    recv_message,
    send_message,
)
from oaf_box.executor.files import write_run_file

__all__ = [
    "CONNECT_DEADLINE_S",
    "GRACE_S",
    "ChannelRefused",
    "CodeChannel",
    "Outcome",
    "UnsafePath",
    "open_beneath",
]

#: How long the executor waits for the code runner's socket to appear.
CONNECT_DEADLINE_S = 30.0
#: The executor's own bound past the invocation's timeout.
GRACE_S = 10.0
#: How long the code runner has to prove the channel secret.
HANDSHAKE_S = 5.0
_MAX_NAME = 255
_PEERCRED = struct.Struct("3i")


class UnsafePath(Exception):
    """A path on the shared volume is not one the executor reads."""


class ChannelRefused(Exception):
    """The code side broke the channel's rules; ``reason`` is a code, never its content."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Outcome:
    """An invocation's end: ``value`` on success, otherwise ``kind`` (``ERROR_KINDS``, or
    ``channel_refused`` / ``unreachable``) and the code's ``traceback``; ``log`` is its prints;
    ``exception_type`` the class name of what a ``code_error`` raised, when the code side sent one
    in ``EXCEPTION_TYPE_NAMES``."""

    value: Any = None
    kind: str | None = None
    traceback: str = ""
    log: str = ""
    reason: str | None = None
    exception_type: str | None = None


def open_beneath(root: Path, relative: str, max_bytes: int) -> bytes:
    """The bytes of ``root/relative``, read without following any symlink, beneath ``root`` only.

    Refused: an absolute path, an empty, ``.`` or ``..`` component, a symlink anywhere, anything
    but a regular file, a file with more than one link, or more than ``max_bytes``."""
    parts = relative.split("/")
    if not relative or relative.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise UnsafePath("not a plain relative path")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fds: list[int] = []
    try:
        fds.append(os.open(root, flags | os.O_DIRECTORY))
        for part in parts[:-1]:
            fds.append(os.open(part, flags | os.O_DIRECTORY, dir_fd=fds[-1]))
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=fds[-1])
        fds.append(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise UnsafePath("not a regular file with one link")
        if info.st_size > max_bytes:
            raise UnsafePath("larger than allowed")
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise UnsafePath("larger than allowed")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        # ELOOP (a symlink), ENOTDIR, ENOENT: a path this executor does not read.
        raise UnsafePath("not readable beneath the volume") from None
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _safe_socket_path(scratch: Path, code_uid: int) -> Path:
    path = scratch
    for part in SOCKET_NAME.split("/"):
        path = path / part
        info = path.lstat()  # never follows: a symlink is seen as one
        if stat.S_ISLNK(info.st_mode):
            raise ChannelRefused("socket_path_symlink")
    if not stat.S_ISSOCK(info.st_mode):
        raise ChannelRefused("socket_path_not_a_socket")
    if info.st_uid != code_uid:
        raise ChannelRefused("socket_owner")
    return path


class CodeChannel:
    """One connection to the code runner, reused across invocations and dropped on any breach."""

    def __init__(
        self,
        client: BoxClient,
        *,
        scratch: Path = Path(SCRATCH_DIR),
        code_uid: int = CODE_UID,
        connect_deadline_s: float = CONNECT_DEADLINE_S,
        secret_file: Path = Path(CHANNEL_SECRET_FILE),
    ) -> None:
        self.client = client
        self.secret_file = secret_file
        self.scratch = scratch
        self.code_uid = code_uid
        self.connect_deadline_s = connect_deadline_s
        self._sock: socket.socket | None = None
        #: The files the code wrote through ``write_file`` in this box, by id.
        self.written: list[str] = []

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _connect(self) -> socket.socket:
        if self._sock is not None:
            return self._sock
        deadline = time.monotonic() + self.connect_deadline_s
        while True:
            try:
                path = _safe_socket_path(self.scratch, self.code_uid)
                break
            except FileNotFoundError:
                if time.monotonic() >= deadline:
                    raise ChannelRefused("socket_missing") from None
                time.sleep(0.1)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(str(path))
            _, uid, _ = _PEERCRED.unpack(
                sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEERCRED.size)
            )
        except OSError:
            sock.close()
            raise ChannelRefused("socket_unreachable") from None
        if uid != self.code_uid:
            sock.close()
            raise ChannelRefused("peer_not_code_user")
        if not self._handshake(sock):
            sock.close()
            raise ChannelRefused("runner_not_proven")
        self._sock = sock
        return sock

    def _handshake(self, sock: socket.socket) -> bool:
        """Both sides prove the per-box secret (``helper.proof``). The code user, being the code
        runner's user, can replace the socket but cannot know the secret: the runner removed its
        copy and is not dumpable before any user code ran."""
        try:
            secret = read_secret(self.secret_file)
        except ChannelSecretMissing:
            raise ChannelRefused("secret_missing") from None
        deadline = time.monotonic() + HANDSHAKE_S
        ours = new_nonce()
        try:
            send_message(sock, {"type": "hello", "nonce": ours})
            hello = recv_message(sock, 4096, deadline=deadline)
            theirs = hello.get("nonce")
            if (
                set(hello) != {"type", "nonce", "proof"}
                or hello["type"] != "hello"
                or not isinstance(theirs, str)
                or len(theirs) != 32
                or not proof_matches(proof(secret, "runner", ours, theirs), hello.get("proof"))
            ):
                return False
            send_message(sock, {"type": "proof", "proof": proof(secret, "executor", ours, theirs)})
        except (ChannelClosed, OSError):
            return False
        finally:
            sock.settimeout(None)
        return True

    async def invoke(self, code: str, value: Any, mode: str, timeout_s: int) -> Outcome:
        """Run ``code`` once on ``value`` (an item, or the list of items) and return its outcome."""
        try:
            sock = self._connect()
        except ChannelRefused as refused:
            return Outcome(kind="channel_refused", reason=refused.reason)
        deadline = time.monotonic() + timeout_s + GRACE_S
        try:
            run = {
                "type": "run",
                "code": code,
                "input": value,
                "mode": mode,
                "timeout_s": timeout_s,
            }
            await asyncio.to_thread(send_message, sock, run, MAX_ANSWER_FRAME_BYTES)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close()
                    return Outcome(
                        kind="timeout", traceback="the code runner did not answer in time"
                    )
                # Off the event loop, so the run's events keep draining while the code runs; the
                # whole frame must arrive by the deadline, however slowly it is sent.
                message = await asyncio.to_thread(recv_message, sock, MAX_FRAME_BYTES, deadline)
                kind = message["type"]
                if kind not in CODE_SIDE_MESSAGES:
                    raise ChannelRefused("message_not_allowed")
                if kind == "result":
                    return _result(message)
                if kind == "error":
                    return _failure(message)
                answer = await (
                    self._read(message) if kind == "read_file" else self._write(message)
                )
                await asyncio.to_thread(send_message, sock, answer, MAX_ANSWER_FRAME_BYTES)
        except ChannelRefused as refused:
            self.close()
            return Outcome(kind="channel_refused", reason=refused.reason)
        except FrameTooLarge:
            self.close()
            return Outcome(kind="output_too_large", traceback="the code sent more than a frame")
        except TimeoutError:
            self.close()
            return Outcome(kind="timeout", traceback="the code runner did not answer in time")
        except (ChannelClosed, OSError):
            self.close()
            return Outcome(kind="channel_refused", reason="channel_broken")

    async def _read(self, message: dict[str, Any]) -> dict[str, Any]:
        ref, max_bytes = message.get("file_ref"), message.get("max_bytes")
        if set(message) != {"type", "file_ref", "max_bytes"}:
            raise ChannelRefused("message_fields")
        if not isinstance(ref, dict) or not isinstance(ref.get("$file"), str):
            raise ChannelRefused("file_ref_invalid")
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 1:
            raise ChannelRefused("max_bytes_invalid")
        try:
            data = await self.client.read_file(ref["$file"], min(max_bytes, MAX_FILE_BYTES))
        except (FileTooLarge, Refused, Unreachable):
            return {"type": "refused", "code": "step.file_unreadable"}
        return {"type": "file", "data": base64.b64encode(data).decode()}

    async def _write(self, message: dict[str, Any]) -> dict[str, Any]:
        if set(message) != {"type", "name", "content_type", "path"}:
            raise ChannelRefused("message_fields")
        name, content_type, path = message["name"], message["content_type"], message["path"]
        if not isinstance(name, str) or not 0 < len(name) <= _MAX_NAME or "/" in name:
            raise ChannelRefused("name_invalid")
        if not isinstance(content_type, str) or not 0 < len(content_type) <= 255:
            raise ChannelRefused("content_type_invalid")
        if not isinstance(path, str):
            raise ChannelRefused("path_invalid")
        try:
            data = open_beneath(self.scratch, path, MAX_FILE_BYTES)
        except UnsafePath:
            return {"type": "refused", "code": "step.file_unreadable"}
        ref = await write_run_file(self.client, name, content_type, data)
        self.written.append(ref.file_id)
        return {"type": "file_ref", "ref": ref.model_dump(mode="json", by_alias=True)}


def _text(message: dict[str, Any], field: str, limit: int) -> str:
    value = message[field]
    if not isinstance(value, str) or len(value.encode("utf-8", "replace")) > limit:
        raise ChannelRefused(f"{field}_invalid")
    return value


def _result(message: dict[str, Any]) -> Outcome:
    """``result`` ``{value, log}``: exactly those fields, the value within the 10 MB output rule
    and the log within its bound."""
    if set(message) != {"type", "value", "log"}:
        raise ChannelRefused("message_fields")
    log = _text(message, "log", MAX_LOG_BYTES + 64)
    if port_inline_bytes([message["value"]]) > MAX_OUTPUT_BYTES + 2:
        return Outcome(kind="output_too_large", traceback="the result is over 10 MB", log=log)
    return Outcome(value=message["value"], log=log)


_ERROR_FIELDS = frozenset({"type", "kind", "traceback", "log"})


def _failure(message: dict[str, Any]) -> Outcome:
    """``error`` ``{kind, traceback, log}``: exactly those fields, a known kind, bounded text; a
    ``code_error`` may add ``exception_type``, which must pass ``is_exception_type``. The code
    side can send any name, so one not in ``EXCEPTION_TYPE_NAMES`` (a class the code built, under a
    name that may be a secret) is dropped, and the error is a code error without it."""
    if set(message) not in (_ERROR_FIELDS, _ERROR_FIELDS | {"exception_type"}):
        raise ChannelRefused("message_fields")
    if message["kind"] not in ERROR_KINDS:
        raise ChannelRefused("error_kind_not_allowed")
    raised = message.get("exception_type")
    if "exception_type" in message and (
        message["kind"] != "code_error" or not is_exception_type(raised)
    ):
        raise ChannelRefused("exception_type_invalid")
    return Outcome(
        kind=str(message["kind"]),
        traceback=_text(message, "traceback", MAX_TRACEBACK_BYTES),
        log=_text(message, "log", MAX_LOG_BYTES + 64),
        exception_type=raised if raised in EXCEPTION_TYPE_NAMES else None,
    )
