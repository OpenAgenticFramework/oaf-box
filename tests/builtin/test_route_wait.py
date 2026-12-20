# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``_route``'s wait for a person's answer about a site, and its choice of route, in process
(OpenAgenticFramework#55): what the package tests cannot time without waiting minutes."""

import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from oaf_box.builtin import _route
from oaf_box.builtin._route import Asking, Failure, free_route

_PENDING = b'{"error": {"code": "broker.host_access_pending", "message": "asked"}}'
_DENIED = b'{"error": {"code": "broker.host_denied", "message": "no"}}'


class Script:
    """A broker answering from a list of ``(status, body)``; the last answer repeats."""

    def __init__(self, answers: list[tuple[int, bytes]]) -> None:
        self.answers = answers
        self.seen: list[tuple[str, str, bytes]] = []
        self.url = ""


@pytest.fixture
def script() -> Iterator[Script]:
    made = Script([(200, b"ok")])

    class Handler(BaseHTTPRequestHandler):
        def _any(self) -> None:
            size = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(size) if size else b""
            made.seen.append((self.command, self.path, body))
            status, data = made.answers.pop(0) if len(made.answers) > 1 else made.answers[0]
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _any

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    made.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield made
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_route, "RESEND_S", 0.05)


def _send(script: Script, body: bytes | None = None) -> tuple[_route.Response, float | None]:
    base = f"{script.url}/c/free.news.example.org"
    return Asking().send(base, "news.example.org", "POST", "/x?a=1", body=body)


def test_pending_is_resent_until_another_answer(script: Script) -> None:
    script.answers = [(409, _PENDING), (409, _PENDING), (200, b"done")]
    answer, _ = _send(script, b"same")
    assert (answer.status, answer.body) == (200, b"done")
    assert script.seen == [("POST", "/c/free.news.example.org/x?a=1", b"same")] * 3


def test_denied_is_tool_host_denied_naming_the_host(script: Script) -> None:
    script.answers = [(409, _PENDING), (403, _DENIED)]
    with pytest.raises(Failure) as failed:
        _send(script)
    assert failed.value.oaf_error_code == "tool.host_denied"
    assert str(failed.value) == "news.example.org was not allowed for this run"


def test_another_refusal_is_returned_as_the_answer(script: Script) -> None:
    script.answers = [(403, b'{"error": {"code": "broker.destination_not_bound"}}')]
    answer, _ = _send(script)
    assert answer.broker_code() == "broker.destination_not_bound"


def test_the_wait_is_bounded(script: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_route, "HOST_WAIT_S", 0.3)
    script.answers = [(409, _PENDING)]
    started = time.monotonic()
    with pytest.raises(Failure) as failed:
        _send(script)
    assert failed.value.oaf_error_code == "tool.host_denied"
    assert str(failed.value) == "no answer about news.example.org came in time"
    assert time.monotonic() - started < 1.0


def test_one_call_shares_one_wait(script: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two requests of one call (a redirect's hops) wait out one budget between them: the second
    gets only what the first left, not a fresh one."""
    monkeypatch.setattr(_route, "HOST_WAIT_S", 0.6)
    asking = Asking()
    base = f"{script.url}/c/free.news.example.org"
    script.answers = [(409, _PENDING)] * 8 + [(200, b"one")]
    asking.send(base, "news.example.org", "GET", "/")
    # Six more pendings fit in a fresh 0.6 s budget, not in what is left of this one.
    script.answers = [(409, _PENDING)] * 6 + [(200, b"two")]
    with pytest.raises(Failure, match="came in time"):
        asking.send(base, "news.example.org", "GET", "/")


def test_a_fresh_call_has_a_fresh_wait(script: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control for the test above: the same second request on its own goes through."""
    monkeypatch.setattr(_route, "HOST_WAIT_S", 0.6)
    script.answers = [(409, _PENDING)] * 6 + [(200, b"two")]
    answer, _ = Asking().send(
        f"{script.url}/c/free.news.example.org", "news.example.org", "GET", "/"
    )
    assert answer.body == b"two"


_UNREACHABLE = b'{"error": {"code": "broker.upstream_unreachable", "message": "x"}}'


def test_a_lost_ask_while_waiting_is_sent_again(script: Script) -> None:
    """The broker answers ``upstream_unreachable`` when its ask to M09 fails; once the call is
    waiting, a few of those in a row are resent, so one lost ask does not end a ten minute wait."""
    script.answers = [(409, _PENDING), (502, _UNREACHABLE), (502, _UNREACHABLE), (200, b"ok")]
    answer, _ = _send(script)
    assert answer.body == b"ok"


def test_an_unreachable_site_is_still_an_answer(script: Script) -> None:
    """Before any wait, and after ``LOST_ASKS`` in a row, ``upstream_unreachable`` is the answer."""
    script.answers = [(502, _UNREACHABLE), (200, b"never")]
    answer, _ = _send(script)
    assert answer.broker_code() == "broker.upstream_unreachable"
    script.answers = [(409, _PENDING)] + [(502, _UNREACHABLE)] * (_route.LOST_ASKS + 1)
    script.answers.append((200, b"never"))
    script.seen.clear()
    answer, _ = _send(script)
    assert answer.broker_code() == "broker.upstream_unreachable"
    assert len(script.seen) == 1 + _route.LOST_ASKS + 1


def test_a_listed_site_never_waits(script: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    """A site's own 409 or 403 body naming the broker's codes is not the broker asking: on the
    host's own route the answer comes back at once, as before."""
    monkeypatch.setenv("OAF_ROUTE_FREE_NEWS_EXAMPLE_ORG", f"{script.url}/c/free.news.example.org")
    monkeypatch.setenv("OAF_ROUTE_FREE__", f"{script.url}/c/free.*")
    for status, body in ((409, _PENDING), (403, _DENIED)):
        script.answers = [(status, body), (200, b"never")]
        script.seen.clear()
        answer, _ = _send(script)
        assert answer.status == status and len(script.seen) == 1


def test_each_resend_gets_its_own_timeout(script: Script) -> None:
    script.answers = [(409, _PENDING), (200, b"done")]
    stale = time.monotonic() + 0.5
    _, deadline = Asking().send(
        f"{script.url}/c/free.news.example.org", "news.example.org", "GET", "/", deadline=stale
    )
    assert deadline is not None and deadline >= time.monotonic() + _route.TIMEOUT_S - 1


def test_without_a_wait_the_deadline_is_the_callers(script: Script) -> None:
    given = time.monotonic() + 30
    _, deadline = Asking().send(
        f"{script.url}/c/free.news.example.org", "news.example.org", "GET", "/", deadline=given
    )
    assert deadline == given


_LISTED = "http://broker:8080/c/free.example.com"
_WILD = "http://broker:8080/c/free.*"


def test_without_the_wildcard_free_route_is_as_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OAF_ROUTE_FREE_EXAMPLE_COM", _LISTED)
    assert free_route("example.com") == (_LISTED, "example.com")
    for host, code in (
        ("example.com.", "tool.input_invalid"),
        ("bücher.example", "tool.input_invalid"),
        ("other.example", "tool.host_not_allowed"),
    ):
        with pytest.raises(Failure) as failed:
            free_route(host)
        assert failed.value.oaf_error_code == code


def test_with_the_wildcard_a_host_is_normalised_into_the_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OAF_ROUTE_FREE_EXAMPLE_COM", _LISTED)
    monkeypatch.setenv("OAF_ROUTE_FREE__", _WILD)
    assert free_route("example.com") == (_LISTED, "example.com")
    assert free_route("example.com.") == (_LISTED, "example.com")
    assert free_route("other.example") == (
        "http://broker:8080/c/free.other.example",
        "other.example",
    )
    assert free_route("bücher.example") == (
        "http://broker:8080/c/free.xn--bcher-kva.example",
        "xn--bcher-kva.example",
    )
    for host in (
        "",
        ".",
        "a..b",
        "localhost",
        "10.0.0.1",
        "x" * 64 + ".example",
        # IDNA 2003 maps these to another name (strasse.de is not straße.de): refused, so the
        # site asked about is always the site the URL names.
        "straße.de",
        "ﬀ.example",
    ):
        with pytest.raises(Failure) as failed:
            free_route(host)
        assert failed.value.oaf_error_code == "tool.input_invalid", host


def test_a_wildcard_under_another_name_is_not_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    """The setting's name only finds candidates: the URL must name ``free.*`` itself."""
    monkeypatch.setenv("OAF_ROUTE_FREE__", "http://broker:8080/c/free._")
    with pytest.raises(Failure) as failed:
        free_route("other.example")
    assert failed.value.oaf_error_code == "tool.host_not_allowed"
