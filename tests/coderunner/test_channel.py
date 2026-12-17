# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The channel: what the executor accepts from the code side, and how it reads the shared volume."""

import os
import socket
import threading
from pathlib import Path
from typing import Any

import pytest

from oaf_box.coderunner.helper import (
    MAX_OUTPUT_BYTES,
    SOCKET_NAME,
    ChannelClosed,
    new_nonce,
    proof,
    recv_message,
    send_message,
)
from oaf_box.executor.channel import CodeChannel, UnsafePath, open_beneath
from oaf_box.executor.files import items_jsonl  # noqa: F401 - imported for the lab's files
from tests.coderunner.conftest import Runner, plant_secret
from tests.coderunner.test_sandbox import _run_code
from tests.executor.conftest import Lab


async def test_once_per_item_and_once_for_all_contracts(lab: Lab, runner: Runner) -> None:
    """``run(item)`` per item: a dict is one item, a list several, ``None`` none. ``run(items)``
    once for all: a list of dicts. Anything else is the item's (or the step's) code error."""
    per_item = """
def run(item):
    n = item["n"]
    if n == 0:
        return None
    if n == 1:
        return {"n": 1}
    if n == 2:
        return [{"n": 2, "copy": 1}, {"n": 2, "copy": 2}]
    return "not an item"
"""
    result = await _run_code(lab, runner, per_item, [{"n": 0}, {"n": 1}, {"n": 2}, {"n": 3}])
    assert result.outputs["main"] == [{"n": 1}, {"n": 2, "copy": 1}, {"n": 2, "copy": 2}]
    [error] = result.item_errors
    assert (error.code, error.item_index) == ("step.code_error", 3)

    all_items = "def run(items):\n    return [{'total': sum(i['n'] for i in items)}]\n"
    result = await _run_code(lab, runner, all_items, [{"n": 2}, {"n": 3}], mode="all_items")
    assert result.outputs["main"] == [{"total": 5}]

    wrong = "def run(items):\n    return {'total': 1}\n"
    result = await _run_code(lab, runner, wrong, [{"n": 2}], mode="all_items")
    assert result.error is not None and result.error.code == "step.code_error"


async def test_large_return_must_be_file_reference(lab: Lab, runner: Runner) -> None:
    """Over the 10 MB output rule a return is ``step.output_too_large``; the same bytes written
    through ``oaf.write_file`` come back as a file reference."""
    big = f"def run(item):\n    return {{'blob': 'x' * {MAX_OUTPUT_BYTES + 1}}}\n"
    result = await _run_code(lab, runner, big, [{}])
    [error] = result.item_errors
    assert error.code == "step.output_too_large"
    # Refused in the sandbox, before it is sent (the executor's own check is the next layer).
    lines = [e.payload["line"] for e in lab.api.received if e.type == "run.log.appended"]
    assert any("the output is over 10 MB" in line for line in lines)

    as_file = f"""
import oaf
def run(item):
    ref = oaf.write_file("blob.txt", b"x" * {MAX_OUTPUT_BYTES + 1}, "text/plain")
    return {{"file": ref}}
"""
    result = await _run_code(lab, runner, as_file, [{}])
    [item] = result.outputs["main"]
    ref = item["file"]
    assert ref["size"] == MAX_OUTPUT_BYTES + 1
    assert len(lab.api.files[ref["$file"]] or b"") == MAX_OUTPUT_BYTES + 1


async def test_code_reads_a_file_of_the_run_through_the_helper(lab: Lab, runner: Runner) -> None:
    file_id = "file_" + "5" * 32
    lab.api.files[file_id] = b"hello file"
    source = "import oaf\ndef run(item):\n    return {'text': oaf.read_file(item['f']).decode()}\n"
    ref = {"$file": file_id, "name": "a.txt", "content_type": "text/plain", "size": 10}
    result = await _run_code(lab, runner, source, [{"f": ref}])
    assert result.outputs["main"] == [{"text": "hello file"}]


async def test_a_file_the_run_does_not_have_is_refused_to_the_code(
    lab: Lab, runner: Runner
) -> None:
    source = """
import oaf
def run(item):
    try:
        oaf.read_file({"$file": "file_" + "6" * 32})
    except Exception as refused:
        return {"refused": str(refused)}
    return {"refused": None}
"""
    result = await _run_code(lab, runner, source, [{}])
    assert result.outputs["main"] == [{"refused": "step.file_unreadable"}]


# ---------------------------------------------------------------------- a hostile code side

SECRET = b"planted-channel-secret-" + b"0123456789abcdef" * 2


def _prove(conn: socket.socket, secret: bytes | None) -> None:
    """The runner's half of the handshake, as a fake that knows ``secret`` (or does not)."""
    hello = recv_message(conn, 1 << 30)
    ours = new_nonce()
    shown = proof(secret, "runner", hello["nonce"], ours) if secret is not None else "0" * 64
    send_message(conn, {"type": "hello", "nonce": ours, "proof": shown})


class FakeRunner:
    """A code side that says whatever the test wants, as tampered-with code could."""

    def __init__(
        self,
        scratch: Path,
        replies: list[dict[str, Any]],
        *,
        hold: bool = False,
        secret: bytes | None = SECRET,
    ) -> None:
        """``secret``: what this fake proves in the handshake (``None``: it cannot; it answers
        the executor's ``hello`` with a made-up proof)."""
        self.hold = hold
        self.secret = secret
        self.scratch = scratch
        self.replies = replies
        self.received: list[dict[str, Any]] = []
        self.connections = 0
        run_dir = scratch / "run"
        run_dir.mkdir(parents=True)
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(scratch / SOCKET_NAME))
        self.server.listen(4)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            conn, _ = self.server.accept()
            self.connections += 1
            with conn:
                try:
                    hello = recv_message(conn, 1 << 30)
                    ours = new_nonce()
                    shown = (
                        proof(self.secret, "runner", hello["nonce"], ours)
                        if self.secret is not None
                        else "0" * 64
                    )
                    send_message(conn, {"type": "hello", "nonce": ours, "proof": shown})
                    self.received.append(recv_message(conn, 1 << 30))  # the executor's proof
                    while True:
                        self.received.append(recv_message(conn, 1 << 30))
                        if not self.replies:
                            if self.hold:
                                threading.Event().wait(30)  # keeps the connection, says nothing
                            return
                        send_message(conn, self.replies.pop(0), 1 << 30)
                except Exception:  # noqa: BLE001 - the executor closed it
                    continue


def _channel(lab: Lab, scratch: Path, **kwargs: Any) -> CodeChannel:
    kwargs.setdefault(
        "secret_file", plant_secret(scratch.parent, "exec-secret-" + scratch.name, SECRET)
    )
    return CodeChannel(
        lab.clients[-1] if lab.clients else lab.box(),
        scratch=scratch,
        code_uid=os.getuid(),
        connect_deadline_s=2.0,
        **kwargs,
    )


async def test_unlisted_channel_message_closes_invocation(lab: Lab, tmp_path: Path) -> None:
    fake = FakeRunner(
        tmp_path, [{"type": "shell", "cmd": "id"}, {"type": "result", "value": {}, "log": ""}]
    )
    channel = _channel(lab, tmp_path)
    outcome = await channel.invoke("def run(item): pass", {}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == ("channel_refused", "message_not_allowed")
    # The connection was closed: the next invocation is a new one.
    outcome = await channel.invoke("def run(item): pass", {}, "per_item", 5)
    assert outcome.kind is None
    assert fake.connections == 2


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ({"type": "error", "kind": "rm -rf", "traceback": "", "log": ""}, "error_kind_not_allowed"),
        (
            {"type": "read_file", "file_ref": {"$file": "file_x"}, "max_bytes": 1, "extra": 1},
            "message_fields",
        ),
        ({"type": "read_file", "file_ref": "file_x", "max_bytes": 1}, "file_ref_invalid"),
        (
            {
                "type": "write_file",
                "name": "../x",
                "content_type": "text/plain",
                "path": "run/out/a",
            },
            "name_invalid",
        ),
    ],
    ids=["unknown-error-kind", "extra-field", "ref-not-an-object", "name-with-a-slash"],
)
async def test_a_malformed_allowed_message_closes_the_invocation(
    lab: Lab, tmp_path: Path, reply: dict[str, Any], reason: str
) -> None:
    """Each malformed message is refused by its own check (the reason names which), with the
    connection still open behind it, so no later failure can stand in for the check."""
    FakeRunner(tmp_path, [reply], hold=True)
    outcome = await _channel(lab, tmp_path).invoke("", {}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == ("channel_refused", reason)


async def test_symlink_on_shared_volume_not_followed(lab: Lab, tmp_path: Path) -> None:
    """A ``write_file`` path that is, or passes through, a symlink is refused; so is ``..``, an
    absolute path, a hard link and anything that is not a regular file. The executor answers
    ``refused`` and stores nothing."""
    outside = tmp_path / "outside.txt"
    outside.write_text("secret from outside the volume")
    scratch = tmp_path / "scratch"
    out = scratch / "run" / "out"
    replies: list[dict[str, Any]] = []
    paths = [
        "run/out/link",
        "run/linkdir/file",
        "run/out/../out/plain",
        "/etc/passwd",
        "run/out/hard",
        "run/out/fifo",
    ]
    for path in paths:
        replies.append(
            {"type": "write_file", "name": "f", "content_type": "text/plain", "path": path}
        )
    replies.append({"type": "result", "value": {}, "log": ""})
    fake = FakeRunner(scratch, replies)
    out.mkdir()
    (out / "link").symlink_to(outside)
    (scratch / "run" / "linkdir").symlink_to(tmp_path)
    (tmp_path / "file").write_text("also outside")
    (out / "plain").write_text("fine")
    os.link(outside, out / "hard")
    os.mkfifo(out / "fifo")
    outcome = await _channel(lab, scratch).invoke("", {}, "per_item", 5)
    assert outcome.kind is None
    answers = [m for m in fake.received if m["type"] not in ("run", "proof")]
    assert [a["type"] for a in answers] == ["refused"] * len(paths)
    assert lab.api.files == {}


def test_open_beneath_reads_a_plain_file_and_refuses_the_rest(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_bytes(b"12345")
    assert open_beneath(tmp_path, "d/f", 5) == b"12345"
    with pytest.raises(UnsafePath):
        open_beneath(tmp_path, "d/f", 4)
    (tmp_path / "d" / "l").symlink_to(tmp_path / "d" / "f")
    for bad in ("d/l", "d/../d/f", "/d/f", "", "d//f", "./d/f", "d/missing"):
        with pytest.raises(UnsafePath):
            open_beneath(tmp_path, bad, 100)


async def test_the_socket_must_be_the_code_users_and_not_a_symlink(
    lab: Lab, tmp_path: Path
) -> None:
    real = tmp_path / "real"
    FakeRunner(real, [{"type": "result", "value": {}, "log": ""}])
    owned_by_another = CodeChannel(
        lab.box(), scratch=real, code_uid=os.getuid() + 1, connect_deadline_s=1.0
    )
    outcome = await owned_by_another.invoke("", {}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == ("channel_refused", "socket_owner")

    linked = tmp_path / "linked"
    (linked / "run").mkdir(parents=True)
    (linked / SOCKET_NAME).symlink_to(real / SOCKET_NAME)
    outcome = await _channel(lab, linked).invoke("", {}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == ("channel_refused", "socket_path_symlink")

    not_a_socket = tmp_path / "plain"
    (not_a_socket / "run").mkdir(parents=True)
    (not_a_socket / SOCKET_NAME).write_text("")
    outcome = await _channel(lab, not_a_socket).invoke("", {}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == ("channel_refused", "socket_path_not_a_socket")


async def test_the_peer_must_be_the_code_user(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever passed the path checks, the connected process must be the code user's
    (``SO_PEERCRED``): here the socket is this test's own user, not the expected one."""
    from oaf_box.executor import channel as module

    FakeRunner(tmp_path, [{"type": "result", "value": {}, "log": ""}])
    monkeypatch.setattr(module, "_safe_socket_path", lambda scratch, uid: scratch / SOCKET_NAME)
    other = CodeChannel(
        lab.box(), scratch=tmp_path, code_uid=os.getuid() + 1, connect_deadline_s=1.0
    )
    outcome = await other.invoke("", {}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == ("channel_refused", "peer_not_code_user")


async def test_a_code_runner_that_never_answers_is_a_timeout(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oaf_box.executor import channel as module

    monkeypatch.setattr(module, "GRACE_S", 0.5)
    fake = FakeRunner(tmp_path, [], hold=True)  # takes the run and says nothing
    outcome = await _channel(lab, tmp_path).invoke("", {}, "per_item", 1)
    assert outcome.kind == "timeout"
    assert [m["type"] for m in fake.received] == ["proof", "run"]


async def test_a_frame_over_the_bound_is_never_read(lab: Lab, tmp_path: Path) -> None:
    """The code side announces a frame larger than any result may be: the executor stops before
    reading it, and the invocation is over the output rule."""
    import struct

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(tmp_path / SOCKET_NAME))
    server.listen(1)

    def announce() -> None:
        conn, _ = server.accept()
        _prove(conn, SECRET)
        recv_message(conn, 1 << 30)  # the executor's proof
        recv_message(conn, 1 << 30)  # the run
        conn.sendall(struct.pack(">I", 1 << 30))
        threading.Event().wait(10)  # hold the connection: the bound, not a close, must end it

    threading.Thread(target=announce, daemon=True).start()
    outcome = await _channel(lab, tmp_path).invoke("", {}, "per_item", 5)
    assert outcome.kind == "output_too_large"


# ---------------------------------------------------------------------- round 1


async def test_a_socket_that_cannot_prove_the_secret_is_refused(lab: Lab, tmp_path: Path) -> None:
    """User code can put a socket of its own (the code user's, so it passes the owner and peer
    checks) where the runner's was. It cannot prove the per-box secret, so the executor sends it
    nothing: not the code, not the items."""
    fake = FakeRunner(tmp_path, [{"type": "result", "value": {}, "log": ""}], secret=None)
    outcome = await _channel(lab, tmp_path).invoke("print('secret code')", {"x": 1}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == ("channel_refused", "runner_not_proven")
    assert not [m for m in fake.received if m["type"] == "run"]


async def test_no_secret_no_channel(lab: Lab, tmp_path: Path) -> None:
    FakeRunner(tmp_path, [{"type": "result", "value": {}, "log": ""}])
    channel = _channel(lab, tmp_path, secret_file=tmp_path / "absent")
    outcome = await channel.invoke("", {}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == ("channel_refused", "secret_missing")


async def test_the_runner_refuses_a_client_without_the_secret(lab: Lab, runner: Runner) -> None:
    """A client that connects to the runner's socket (user code could) and cannot prove the
    secret gets no invocation. The runner closes it as soon as the handshake fails, which the
    client may see as a closed connection, a reset or a broken pipe on its next write; all three
    are the refusal. What must not happen is an answer to its ``run``. Then the runner is still
    up and serves a client that proves the secret."""
    import time

    path = runner.scratch / SOCKET_NAME
    deadline = time.monotonic() + 5
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    hostile = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    hostile.connect(str(path))
    hostile.settimeout(5)
    run = {
        "type": "run",
        "code": "def run(i): return {'served': True}",
        "input": {},
        "mode": "per_item",
        "timeout_s": 5,
    }
    answer: dict[str, Any] | None = None
    try:
        send_message(hostile, {"type": "hello", "nonce": new_nonce()})
        recv_message(hostile)  # the runner's hello: its proof is useless without the secret
        send_message(hostile, {"type": "proof", "proof": "0" * 64})
        send_message(hostile, run)
        answer = recv_message(hostile)
    except (ChannelClosed, BrokenPipeError, ConnectionResetError):
        pass  # closed by the runner: the refusal
    finally:
        hostile.close()
    assert answer is None, f"the runner answered a client without the secret: {answer}"

    # Still up: the next client, with the secret, is served.
    channel = runner.channel(lab.box())
    try:
        outcome = await channel.invoke(run["code"], {}, "per_item", 5)
    finally:
        channel.close()
    assert (outcome.kind, outcome.value) == (None, {"served": True})


async def test_a_slow_drip_frame_from_the_runner_is_an_executor_timeout(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The executor reads every frame under the invocation's deadline: a frame sent one byte at a
    time never holds it past ``timeout_s + GRACE_S``."""
    import struct
    import time

    from oaf_box.executor import channel as module

    monkeypatch.setattr(module, "GRACE_S", 0.5)
    (tmp_path / "run").mkdir()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(tmp_path / SOCKET_NAME))
    server.listen(1)

    def drip() -> None:
        conn, _ = server.accept()
        _prove(conn, SECRET)
        recv_message(conn, 1 << 30)  # the proof
        recv_message(conn, 1 << 30)  # the run
        conn.sendall(struct.pack(">I", 1000))
        for _ in range(100):
            try:
                conn.sendall(b" ")
            except OSError:
                return
            time.sleep(0.2)

    threading.Thread(target=drip, daemon=True).start()
    started = time.monotonic()
    outcome = await _channel(lab, tmp_path).invoke("", {}, "per_item", 1)
    assert outcome.kind == "timeout"
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    ("reply", "kind", "reason"),
    [
        (
            {"type": "result", "value": {}, "log": "", "extra": 1},
            "channel_refused",
            "message_fields",
        ),
        ({"type": "result", "value": {}}, "channel_refused", "message_fields"),
        (
            {"type": "error", "kind": "code_error", "traceback": ""},
            "channel_refused",
            "message_fields",
        ),
        (
            {"type": "error", "kind": "code_error", "traceback": "x" * 40_000, "log": ""},
            "channel_refused",
            "traceback_invalid",
        ),
        ({"type": "result", "value": {}, "log": "x" * 70_000}, "channel_refused", "log_invalid"),
        (
            {"type": "result", "value": {"b": "x" * (MAX_OUTPUT_BYTES + 50_000)}, "log": ""},
            "output_too_large",
            None,
        ),
        (
            {
                "type": "error",
                "kind": "code_error",
                "traceback": "",
                "log": "",
                "exception_type": 1,
            },
            "channel_refused",
            "exception_type_invalid",
        ),
        (
            {
                "type": "error",
                "kind": "code_error",
                "traceback": "",
                "log": "",
                "exception_type": "KeyError: 'secret'",
            },
            "channel_refused",
            "exception_type_invalid",
        ),
        (
            {
                "type": "error",
                "kind": "code_error",
                "traceback": "",
                "log": "",
                "exception_type": "E" * 129,
            },
            "channel_refused",
            "exception_type_invalid",
        ),
        (
            {"type": "error", "kind": "timeout", "traceback": "", "log": "", "exception_type": "E"},
            "channel_refused",
            "exception_type_invalid",
        ),
        (
            {"type": "result", "value": {}, "log": "", "exception_type": "KeyError"},
            "channel_refused",
            "message_fields",
        ),
    ],
    ids=[
        "result-extra-field",
        "result-no-log",
        "error-no-log",
        "traceback-over",
        "log-over",
        "value-over-the-output-rule",
        "exception-type-not-a-string",
        "exception-type-with-a-message",
        "exception-type-over-128",
        "exception-type-on-another-kind",
        "exception-type-on-a-result",
    ],
)
async def test_results_and_errors_are_checked_like_every_other_message(
    lab: Lab, tmp_path: Path, reply: dict[str, Any], kind: str, reason: str | None
) -> None:
    FakeRunner(tmp_path, [reply], hold=True)
    outcome = await _channel(lab, tmp_path).invoke("", {}, "per_item", 5)
    assert (outcome.kind, outcome.reason) == (kind, reason)


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("json.decoder.JSONDecodeError", "json.decoder.JSONDecodeError"),
        ("KeyError", "KeyError"),
        ("sk_live_abc123", None),
        ("mymodule.ParseError", None),
    ],
)
async def test_an_error_s_exception_type_is_kept_only_when_known(
    lab: Lab, tmp_path: Path, sent: str, kept: str | None
) -> None:
    """A ``code_error``'s ``exception_type`` is kept only when it names a known class; any other
    well-formed name is dropped and the error stays a code error."""
    reply = {
        "type": "error",
        "kind": "code_error",
        "traceback": "",
        "log": "",
        "exception_type": sent,
    }
    FakeRunner(tmp_path, [reply], hold=True)
    outcome = await _channel(lab, tmp_path).invoke("", {}, "per_item", 5)
    assert (outcome.kind, outcome.exception_type) == ("code_error", kept)
