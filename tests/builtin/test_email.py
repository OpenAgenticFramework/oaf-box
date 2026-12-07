# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Email through the broker's mail routes: the tools hold no password (OpenAgenticFramework#668).

The tools run as the box runs them, in their own processes, and reach the broker's two mail routes
for ``MAIL_CONNECTION``. The broker's side (``tests.builtin.mail_broker``) logs in to real IMAP and
SMTP servers over verified TLS with the password only it holds. ``_traces`` searches everything of
the tool's that a box could expose -- every same-user process's environment and command line while
the tool waits on the broker, the tool's environment as the runner builds it, and the files under
the box's directories -- for the planted password; the negative control proves the search finds
one when a build hands it over.
"""

import json
import os
import tempfile
from contextlib import contextmanager
from email import message_from_bytes
from pathlib import Path

import pytest
from oaf_kernel.contracts.m05_tools import ToolCall

from oaf_box.builtin import email
from oaf_box.library.routes import BROKER_TOKEN_ENV, ROUTE_ENV_PREFIX
from oaf_box.library.runner import BoxToolRunner
from tests.builtin import mail
from tests.builtin.conftest import BROKER_TOKEN, EMAIL_TOOLS, MAIL_CONNECTION, Box, MakeBox
from tests.builtin.upstream import KEY, MAIL_READ, MAIL_SEND, TOOL_ROUTES

SEND = {"to": ["bob@example.com"], "subject": "Weekly report", "body": "Numbers."}


def mail_message(n: int) -> bytes:
    return (
        f"From: Carol <carol@example.com>\r\nTo: agent@example.test\r\nSubject: Filler {n}\r\n"
        f"Message-ID: <filler-{n}@example.com>\r\n\r\nfiller\r\n"
    ).encode()


SECRET = mail.PASSWORD.encode()


def _tool(box: Box, name: str):  # type: ignore[no-untyped-def]
    return box.runner._tools[(name, 1)]


def _env(runner: BoxToolRunner, tool) -> dict[str, str]:  # type: ignore[no-untyped-def]
    """A tool's environment as the runner builds it for a call (its lease closed after)."""
    with runner._environment(tool) as env:
        return dict(env)


def _processes() -> list[str]:
    """Every process this user can read whose environment or command line holds the password:
    the tool's own, while it waits on the broker, among them."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        for part in ("environ", "cmdline"):
            try:
                data = (entry / part).read_bytes()
            except OSError:
                continue
            if SECRET in data:
                found.append(f"{entry.name}/{part}")
    return found


def _files(*roots: Path) -> list[str]:
    found = []
    for root in roots:
        for path in root.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink() and SECRET in path.read_bytes():
                    found.append(str(path))
            except OSError:
                continue
    return found


def _tool_dirs() -> list[Path]:
    """The tools' own HOME and TMPDIR while they run (``oaf-tool-*``)."""
    return list(Path(tempfile.gettempdir()).glob("oaf-tool-*"))


def _watch(box: Box, seen: list[str], roots: list[Path]) -> None:
    """While each mail request waits at the broker, search the tool's process and files."""

    def probe() -> None:
        seen.extend(_processes())
        seen.extend(_files(*_tool_dirs(), *roots))

    box.mail.routes.probes.append(probe)


async def _traces(box: Box, roots: list[Path]) -> list[str]:
    seen: list[str] = []
    _watch(box, seen, roots)
    for name in EMAIL_TOOLS:
        env = _env(box.runner, _tool(box, name))
        if SECRET.decode() in json.dumps(env):
            seen.append(f"{name}: environment")
    await box.call("email.read", {"limit": 2})
    await box.call("email.send", SEND, KEY)
    await box.call("email.find_sent", SEND, KEY)
    return seen


def _routes_of(box: Box, name: str) -> list[str]:
    env = _env(box.runner, _tool(box, name))
    return sorted(v.rsplit("/c/", 1)[1] for k, v in env.items() if k.startswith(ROUTE_ENV_PREFIX))


async def test_each_tool_gets_only_its_own_mail_route_and_the_broker_token(box: Box) -> None:
    """Per tool, not per kind (#668 review round 1): reading never carries the route that sends,
    and sending never carries the one that reads, though both are bound to all three."""
    assert TOOL_ROUTES["email.read"] == [MAIL_READ, MAIL_SEND]  # both bound ...
    assert _routes_of(box, "email.read") == [MAIL_READ]  # ... one given
    assert _routes_of(box, "email.find_sent") == [MAIL_READ]
    assert _routes_of(box, "email.send") == [MAIL_SEND]
    env = _env(box.runner, _tool(box, "email.read"))
    # A per-call lease token, never the run's broker token itself (oaf-box#108).
    assert env[BROKER_TOKEN_ENV] and env[BROKER_TOKEN_ENV] != BROKER_TOKEN
    assert "OAF_INJECTED_FILE" not in env
    assert not [k for k in env if "PASSWORD" in k.upper() or "INJECT" in k.upper()]
    # A route of another connection bound to it is not offered: only imap_smtp's templates.
    other = box.runner.with_routes({r: box.broker.base(r) for r in TOOL_ROUTES["gmail.read"]})
    assert not [k for k in _env(other, _tool(box, "email.read")) if "GMAIL" in k]


async def test_read_cannot_send(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    """In the read tool's environment the send code finds no send route: refused before any
    request, nothing delivered. (``connection_route`` alone would answer the lone read route for
    any template; the email tools choose by the route's full name.)"""

    def use(env: dict[str, str]) -> None:
        for key in [k for k in os.environ if k.startswith(ROUTE_ENV_PREFIX)]:
            monkeypatch.delenv(key)
        for key, value in env.items():
            if key.startswith(ROUTE_ENV_PREFIX) or key == BROKER_TOKEN_ENV:
                monkeypatch.setenv(key, value)

    with box.runner._environment(_tool(box, "email.read")) as env:
        use(env)
        with pytest.raises(email.Failure) as refused:
            email.send_message(SEND, KEY)
    assert refused.value.oaf_error_code == "broker.destination_not_bound"
    assert box.mail.routes.requests == [] and box.mail.server.delivered == []
    # The same code in the send tool's environment, through its own live lease, does send.
    with box.runner._environment(_tool(box, "email.send")) as env:
        use(env)
        assert email.send_message(SEND, KEY) == {"message_id": email.message_id(KEY)}


async def test_the_password_is_used_broker_side_and_never_reaches_the_tool(
    box: Box, tmp_path: Path
) -> None:
    traces = await _traces(box, [tmp_path])
    assert traces == []
    # And it was used: every request logged in at the real servers, with that password, from the
    # broker's side. The scan above passing is not a scan of nothing.
    assert box.mail.server.logins
    assert {(kind, user, pw) for kind, user, pw in box.mail.server.logins} == {
        ("imap", mail.USERNAME, mail.PASSWORD),
        ("smtp", mail.USERNAME, mail.PASSWORD),
    }
    assert [t for t, _, _ in box.mail.routes.requests][:1] == ["mail_read"]


class _InjectingRunner(BoxToolRunner):
    """A deliberately wrong build: the shape this change removed, a connection's password handed
    to the tool as a file it is pointed at. ``_traces`` must catch it."""

    injected_dir: Path

    @contextmanager
    def _environment(self, tool):  # type: ignore[no-untyped-def]
        with super()._environment(tool) as env:
            path = self.injected_dir / f"injected.{MAIL_CONNECTION}.json"
            path.write_text(json.dumps({"fields": {"password": mail.PASSWORD}}))
            env["OAF_INJECTED_FILE"] = str(path)
            yield env


async def test_the_search_finds_a_password_a_wrong_build_hands_the_tool(
    box: Box, tmp_path: Path
) -> None:
    injected = tmp_path / "run-oaf"
    injected.mkdir()
    box.runner.__class__ = _InjectingRunner
    box.runner.injected_dir = injected  # type: ignore[attr-defined]
    traces = await _traces(box, [injected])
    assert traces, "the search found nothing in a build that hands the tool the password"
    assert any(t.endswith(f"injected.{MAIL_CONNECTION}.json") for t in traces)


async def test_read_returns_the_newest_first_without_marking_them_read(box: Box) -> None:
    result = await box.call("email.read", {"limit": 2})
    assert result.output is not None, result.error
    messages = result.output["messages"]
    assert [m["subject"] for m in messages] == ["Note 3", "Note 2"]
    assert messages[0] == {
        "uid": 3,
        "message_id": "<note-3@example.com>",
        "from": "Alice <alice@example.com>",  # the display name is kept
        "to": "agent@example.test",
        "subject": "Note 3",
        "date": "Mon, 16 Nov 2026 09:03:00 +0000",
        "body": "Hello 3 from Alice\n",
        "truncated": False,
    }
    assert result.untrusted is True
    # One list, then one fetch per message, each on the read route.
    assert box.mail.routes.requests == [
        ("mail_read", "GET", "/mailboxes/INBOX/messages"),
        ("mail_read", "GET", "/mailboxes/INBOX/messages/3"),
        ("mail_read", "GET", "/mailboxes/INBOX/messages/2"),
    ]
    assert not [c for c in box.mail.server.commands if c.startswith(("SELECT", "UID STORE"))]


async def test_unseen_only_is_the_newest_unread_across_the_mailbox(box: Box) -> None:
    """The old meaning, kept (#668 review round 1): an unread message older than any number of
    read ones is found, because the server searches ``UNSEEN``, not the tool among a page."""
    inbox = box.mail.server.mailboxes["INBOX"]
    for n in range(105):
        inbox.append(mail_message(n))
    box.mail.server.seen.update(("INBOX", uid) for uid in range(2, len(inbox) + 1))
    result = await box.call("email.read", {"limit": 1, "unseen_only": True})
    assert result.output is not None, result.error
    assert [m["uid"] for m in result.output["messages"]] == [1]
    assert box.mail.routes.lists[-1] == {
        "mailbox": "INBOX",
        "limit": 1,
        "unseen": True,
        "message_id": None,
    }


async def test_send_names_the_keys_message_id_never_the_key(box: Box) -> None:
    result = await box.call("email.send", SEND, KEY)
    assert result.output == {"message_id": email.message_id(KEY)}, result.error
    sender, recipients, raw = box.mail.server.delivered[-1]
    assert (sender, recipients) == (mail.USERNAME, ["bob@example.com"])
    message = message_from_bytes(raw)
    assert message["Message-ID"] == email.message_id(KEY)
    assert message["From"] == mail.USERNAME
    assert KEY.encode() not in raw
    assert box.mail.routes.requests == [("mail_send", "POST", "/messages")]


async def test_reconcile_finds_a_keyed_send_however_many_came_after_it(box: Box) -> None:
    sent = box.mail.server.mailboxes["Sent"]
    for n in range(105):
        sent.append(mail_message(n))
    outcome = await box.runner.reconcile(
        ToolCall(tool_id="email.send", schema_version=1, input=SEND, idempotency_key=KEY)
    )
    assert outcome.outcome == "done" and outcome.result is not None
    assert box.mail.routes.lists[-1]["message_id"] == email.message_id(KEY)


async def test_reconcile_finds_the_sent_message(box: Box) -> None:
    outcome = await box.runner.reconcile(
        ToolCall(tool_id="email.send", schema_version=1, input=SEND, idempotency_key=KEY)
    )
    assert outcome.outcome == "done" and outcome.result is not None
    assert outcome.result.output == {"message_id": email.message_id(KEY)}


async def test_finding_nothing_is_unknown_never_not_done(box: Box) -> None:
    box.mail.server.mailboxes["Sent"] = []
    outcome = await box.runner.reconcile(
        ToolCall(tool_id="email.send", schema_version=1, input=SEND, idempotency_key=KEY)
    )
    assert outcome.outcome == "unknown"
    # A sent mailbox the server does not have (Gmail calls it "[Gmail]/Sent Mail") is unknown too.
    del box.mail.server.mailboxes["Sent"]
    outcome = await box.runner.reconcile(
        ToolCall(tool_id="email.send", schema_version=1, input=SEND, idempotency_key=KEY)
    )
    assert outcome.outcome == "unknown"


async def test_a_refused_login_is_needs_attention_without_the_servers_text(box: Box) -> None:
    box.mail.routes.password = "not-the-password"
    result = await box.call("email.read", {})
    assert result.error is not None
    assert result.error.code == "connection.needs_attention"
    assert "refused" not in result.error.message or "HTTP 401" in result.error.message
    assert mail.USERNAME not in result.error.message


async def test_a_mailbox_the_route_cannot_spell_is_refused_before_anything_is_sent(
    box: Box,
) -> None:
    result = await box.call("email.read", {"mailbox": "[Gmail]/Sent Mail"})
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert box.mail.routes.requests == []


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "broker.destination_not_bound"), (403, "broker.path_refused")],
)
async def test_a_refused_fetch_is_the_refusal_not_a_vanished_message(
    box: Box, status: int, code: str
) -> None:
    """Only a plain not-found means the message is gone; a 404 carrying a broker code is that
    refusal, surfaced, never a quietly shorter list (#668 review round 2)."""
    box.mail.routes.refuse_fetch = (status, code)
    result = await box.call("email.read", {"limit": 2})
    assert result.error is not None and result.error.code == code


async def test_a_message_gone_between_list_and_fetch_is_left_out(box: Box) -> None:
    box.mail.routes.refuse_fetch = None
    original = box.mail.routes._fetch

    def gone(mailbox: str, uid: int):  # type: ignore[no-untyped-def]
        if uid == 3:
            return 404, b"{}", {"Content-Type": "application/json"}
        return original(mailbox, uid)

    box.mail.routes._fetch = gone  # type: ignore[method-assign]
    result = await box.call("email.read", {"limit": 2})
    assert result.output is not None, result.error
    assert [m["uid"] for m in result.output["messages"]] == [2]


async def test_a_broker_refusal_is_answered_with_its_own_code(box: Box) -> None:
    result = await box.call("email.read", {"mailbox": "Trash"})
    assert result.error is not None and result.error.code == "broker.path_refused"


async def test_without_a_mail_route_the_tools_are_not_bound(make_box: MakeBox) -> None:
    box = await make_box({"email.read": []}, ())
    result = await box.call("email.read", {})
    assert result.error is not None and result.error.code == "broker.destination_not_bound"
    assert box.mail.routes.requests == [] and box.mail.server.logins == []


@pytest.mark.parametrize("name", EMAIL_TOOLS)
def test_the_injected_file_path_is_gone(name: str) -> None:
    import oaf_box.library.runner as runner

    for gone in ("INJECTED_ONLY_KINDS", "INJECTED_FILE_ENV", "INJECTED_DIR"):
        assert not hasattr(runner, gone), gone
    assert "OAF_INJECTED_FILE" not in Path(email.__file__).read_text()
    assert name.startswith("email.")
