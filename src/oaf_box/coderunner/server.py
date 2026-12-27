# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``oaf-coderunner``: the code container's process (ADR 0004 points 2-5; UID 10002).

It creates the Unix socket ``<scratch>/run/code.sock`` and waits for the step executor to connect:
the executor listens on nothing. For each ``run`` it starts a fresh subprocess
(``oaf_box.coderunner.sandbox``) with an empty environment, its own session, a private temporary
directory removed afterwards, and the per-invocation limits, then relays the invocation's helper
requests to the executor and its answers back, until the subprocess sends ``result`` or ``error``.

**User code is the same user as this process** (the container cannot change users: no
capabilities, ``no_new_privs``), so nothing here relies on a file permission against it. Instead:

* **The channel secret never reaches user code.** ``serve`` reads the per-box secret M10 wrote
  (``CHANNEL_SECRET_FILE``), removes the file, and makes this process non-dumpable
  (``PR_SET_DUMPABLE`` 0), all before the first invocation: a process of the same user can then
  neither read the file nor this process's memory or environment.
* **Both ends prove the secret on every connection** (``hello`` / ``proof``, HMAC over both
  nonces). User code that connects to this socket cannot pass as the executor, and a socket user
  code puts in this one's place cannot pass as the runner (the executor checks; ``channel``).
* **Every descendant of an invocation dies with it.** This process is a child subreaper
  (``PR_SET_CHILD_SUBREAPER``), so an orphaned grandchild, ``setsid`` or double-forked, is
  re-parented here and not to PID 1. At the deadline and at the end of every invocation, every
  process descending from this one that did not exist before the invocation is killed (walking
  ``/proc``) and reaped, until none is left. Cgroups are not used: a non-root container cannot
  create one (no delegation, ``/sys/fs/cgroup`` read-only), and a PID namespace needs a capability
  the container does not have; the container's own cgroup (``--pids-limit``, memory) is M10's.
* **Every frame is read under the invocation's deadline**, so a frame dripped slowly is a timeout.
* A subprocess that runs past ``timeout_s`` is ``error`` ``timeout``; one killed by
  ``RLIMIT_CPU`` (``SIGXCPU``) is the same; one that closes its channel or ends without a message is
  ``code_error``; one that cannot be started because the system refuses a process is
  ``process_limit``. None of these stops this server.
"""

import argparse
import ctypes
import errno
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from oaf_box.coderunner.helper import (
    CHANNEL_SECRET_FILE,
    MAX_ANSWER_FRAME_BYTES,
    SCRATCH_DIR,
    SOCKET_NAME,
    ChannelClosed,
    FrameTooLarge,
    new_nonce,
    proof,
    proof_matches,
    read_secret,
    recv_message,
    send_message,
)
from oaf_box.coderunner.sandbox import limits

__all__ = [
    "HANDSHAKE_S",
    "SANDBOX_ENV",
    "SECRET_WAIT_S",
    "descendants",
    "harden",
    "invoke",
    "main",
    "serve",
]

#: The whole environment of an invocation: nothing of the box's, no token, no proxy setting.
SANDBOX_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
#: How long a connecting client has to prove the secret.
HANDSHAKE_S = 5.0
#: How long the runner waits at start for M10 to write the channel secret.
SECRET_WAIT_S = 30.0
_KILL_ROUNDS = 50
_PR_SET_DUMPABLE = 4
_PR_SET_CHILD_SUBREAPER = 36


def harden() -> None:
    """This process becomes a child subreaper and non-dumpable (Linux ``prctl``)."""
    libc = ctypes.CDLL(None, use_errno=True)
    for option, value in ((_PR_SET_CHILD_SUBREAPER, 1), (_PR_SET_DUMPABLE, 0)):
        if libc.prctl(option, value, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl failed")


def _parents() -> dict[int, int]:
    found: dict[int, int] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            data = Path(f"/proc/{entry}/stat").read_text()
        except OSError:
            continue
        # The command name is in parentheses and may hold spaces; the ppid follows the last ")".
        fields = data[data.rindex(")") + 2 :].split()
        found[int(entry)] = int(fields[1])
    return found


def descendants(root: int | None = None) -> set[int]:
    """Every process below ``root`` (this process by default)."""
    top = os.getpid() if root is None else root
    parents = _parents()
    below: set[int] = set()
    frontier = {top}
    while frontier:
        frontier = {pid for pid, parent in parents.items() if parent in frontier} - below
        below |= frontier
    return below


def _kill_group(process: "subprocess.Popen[bytes]") -> None:
    """Kill the invocation's process group with one signal: ``limits`` made it its own session. A
    fork cannot outrun one signal, and nothing has to be read first: a fork bomb that also fills the
    container's memory makes ``_kill_new``'s walk of ``/proc`` take longer than the executor waits
    for the answer (oaf-runner#15). ``_kill_new`` still finds what left the group."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # nothing of it is left


def _kill_new(before: set[int]) -> None:
    """Kill and reap every descendant that was not there before the invocation, until none is
    left (a process forking while it is killed is caught by the next round)."""
    for _ in range(_KILL_ROUNDS):
        alive = descendants() - before
        if not alive:
            return
        for pid in alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.01)
        for pid in alive:
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass  # a deeper descendant: re-parented here once its parent dies, then reaped


def _error(kind: str, why: str) -> dict[str, Any]:
    return {"type": "error", "kind": kind, "traceback": why, "log": ""}


def _ended(process: subprocess.Popen[bytes], timeout_s: int) -> dict[str, Any]:
    """The child closed its channel without a final message: what it was."""
    try:
        process.wait(0.2)
    except subprocess.TimeoutExpired:
        return _error("code_error", "the code closed its channel")
    if process.returncode == -signal.SIGXCPU:
        return _error("timeout", f"the code used its CPU limit of {timeout_s} s")
    return _error("code_error", "the code process ended without a result")


def invoke(
    job: dict[str, Any],
    executor: socket.socket,
    scratch: Path,
    *,
    python: str = sys.executable,
) -> dict[str, Any]:
    """Run one invocation and return its final message (``result`` or ``error``); helper requests
    on the way are relayed to ``executor`` and answered."""
    timeout_s = int(job["timeout_s"])
    deadline = time.monotonic() + timeout_s
    before = descendants()
    out_dir = Path(tempfile.mkdtemp(prefix="out-", dir=scratch / "run" / "out"))
    os.chmod(out_dir, 0o755)
    private = Path(tempfile.mkdtemp(prefix="oaf-code-"))
    parent, child = socket.socketpair()
    process: subprocess.Popen[bytes] | None = None
    try:
        env = {**SANDBOX_ENV, "HOME": str(private), "TMPDIR": str(private)}
        try:
            process = subprocess.Popen(
                [python, "-I", "-m", "oaf_box.coderunner.sandbox", str(child.fileno())],
                pass_fds=(child.fileno(),),
                env=env,
                cwd=private,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                preexec_fn=lambda: limits(timeout_s),  # noqa: PLW1509 - limits before Python starts
            )
        except OSError as failure:
            if isinstance(failure, BlockingIOError) or failure.errno == errno.EAGAIN:
                return _error("process_limit", "cannot create a process or thread")
            raise
        child.close()
        job_message = {
            "type": "job",
            "code": job["code"],
            "mode": job["mode"],
            "input": job["input"],
            "scratch": str(scratch),
            "out_dir": str(out_dir),
        }
        try:
            send_message(parent, job_message, MAX_ANSWER_FRAME_BYTES)
        except OSError:
            return _ended(process, timeout_s)
        timed_out = _error("timeout", f"the code ran past its limit of {timeout_s} s")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return timed_out
            ready, _, _ = select.select([parent], [], [], remaining)
            if not ready:
                continue
            try:
                message = recv_message(parent, deadline=deadline)
            except TimeoutError:
                return timed_out
            except FrameTooLarge:
                return _error("output_too_large", "the code sent more than a frame")
            except (ChannelClosed, OSError):
                return _ended(process, timeout_s)
            if message["type"] in ("result", "error"):
                return message
            # A helper request: the executor decides, its answer goes back unchanged.
            send_message(executor, message)
            answer = recv_message(executor, MAX_ANSWER_FRAME_BYTES, deadline=deadline + 10)
            try:
                send_message(parent, answer, MAX_ANSWER_FRAME_BYTES)
            except OSError:
                return _ended(process, timeout_s)
    finally:
        if process is not None:
            _kill_group(process)
        _kill_new(before)
        if process is not None and process.returncode is None:
            try:
                process.wait(1.0)
            except subprocess.TimeoutExpired:
                pass
        parent.close()
        child.close()
        shutil.rmtree(private, ignore_errors=True)
        shutil.rmtree(out_dir, ignore_errors=True)


def _listen(scratch: Path) -> socket.socket:
    run_dir = scratch / "run"
    run_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    (run_dir / "out").mkdir(mode=0o755, exist_ok=True)
    path = scratch / SOCKET_NAME
    try:
        if stat.S_ISSOCK(path.lstat().st_mode) or path.is_symlink():
            path.unlink()
    except FileNotFoundError:
        pass
    # Bound and listening under a temporary name, then renamed into place: the socket appears at
    # its path only once it accepts, so the executor never meets a socket that refuses it.
    staging = run_dir / f".code.sock.{os.getpid()}"
    staging.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(staging))
    server.listen(1)
    # The executor is another user: it must be able to connect, and nothing else is on the volume.
    os.chmod(staging, 0o666)
    os.replace(staging, path)
    return server


def _handshake(executor: socket.socket, secret: bytes) -> bool:
    """The client proves the secret, and so does this runner: ``hello`` {nonce} from the client,
    ``hello`` {nonce, proof} back, then ``proof`` {proof}. Anything else, or too slow, is not the
    executor."""
    deadline = time.monotonic() + HANDSHAKE_S
    try:
        hello = recv_message(executor, 4096, deadline=deadline)
        theirs = hello.get("nonce")
        if hello["type"] != "hello" or not isinstance(theirs, str) or len(theirs) != 32:
            return False
        ours = new_nonce()
        send_message(
            executor,
            {"type": "hello", "nonce": ours, "proof": proof(secret, "runner", theirs, ours)},
        )
        shown = recv_message(executor, 4096, deadline=deadline)
    except (ChannelClosed, OSError):
        return False
    finally:
        executor.settimeout(None)
    return shown["type"] == "proof" and proof_matches(
        proof(secret, "executor", theirs, ours), shown.get("proof")
    )


def serve(
    scratch: Path,
    *,
    secret_file: Path = Path(CHANNEL_SECRET_FILE),
    python: str = sys.executable,
    connections: int | None = None,
    secret_wait_s: float = SECRET_WAIT_S,
) -> None:
    """Read and remove the channel secret, harden this process, then accept executors and serve
    their invocations, one connection at a time."""
    # M10 writes the secret into the container's tmpfs after the container starts (a tmpfs exists
    # only once mounted), as it writes the executor's run token: wait for it, bounded.
    deadline = time.monotonic() + secret_wait_s
    while not secret_file.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    secret = read_secret(secret_file)
    secret_file.unlink(missing_ok=True)
    harden()
    server = _listen(scratch)
    served = 0
    try:
        while connections is None or served < connections:
            executor, _ = server.accept()
            served += 1
            with executor:
                if not _handshake(executor, secret):
                    continue
                while True:
                    try:
                        request = recv_message(executor, MAX_ANSWER_FRAME_BYTES)
                    except (ChannelClosed, OSError):
                        break
                    if request["type"] != "run":
                        break
                    try:
                        final = invoke(request, executor, scratch, python=python)
                        send_message(executor, final)
                    except (ChannelClosed, OSError):
                        break
    finally:
        server.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oaf-coderunner")
    parser.add_argument("--scratch", type=Path, default=Path(SCRATCH_DIR))
    parser.add_argument("--secret-file", type=Path, default=Path(CHANNEL_SECRET_FILE))
    options = parser.parse_args(argv)
    serve(options.scratch, secret_file=options.secret_file)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
