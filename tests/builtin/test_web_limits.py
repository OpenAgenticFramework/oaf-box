# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The web tools' limits (M05 part A, OpenAgenticFramework#598): the two box refusals, redirects
followed only to allowed hosts through their own routes, ``http.request``'s JSON body, the size and
time caps, and results that are always untrusted."""

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from oaf_box.builtin import _route
from tests.builtin.broker import Answer
from tests.builtin.conftest import Box, MakeBox
from tests.builtin.upstream import FEEDS, HTTP, SITE, TOOL_ROUTES

WEB_TOOLS = ("web.fetch", "http.get", "http.request", "rss.read")
#: A second allowed host, the target of the redirects that are followed.
DOCS = "free.docs.example.org"
#: A host the broker has a route for but the agent does not allow: reaching it would show here.
EVIL = "free.evil.example.net"


def _given(tool: str, url: str) -> dict[str, object]:
    return {"url": url, "method": "POST"} if tool == "http.request" else {"url": url}


def _redirect(path: str, location: str, status: int = 302) -> Answer:
    return Answer("GET", path, status=status, body="", headers={"Location": location})


async def _redirect_box(make_box: MakeBox) -> Box:
    routes = {**TOOL_ROUTES, "web.fetch": [SITE, DOCS], "http.get": [SITE, DOCS]}
    box = await make_box(routes, [DOCS, EVIL])
    box.broker.route(EVIL, [Answer("GET", "/", body="must never be read")])
    return box


async def test_web_tools_refuse_an_ip_literal_before_any_request(box: Box) -> None:
    for tool in WEB_TOOLS:
        for url in (
            "https://10.0.0.5/",
            "http://169.254.169.254/latest/meta-data/",
            "https://127.1/",
            "https://0x7f.0.0.1/",
            "https://[::1]/",
        ):
            result = await box.call(tool, _given(tool, url))
            assert result.error is not None, (tool, url)
            assert (tool, url, result.error.code) == (tool, url, "tool.address_literal")
    assert not box.broker.seen


async def test_web_tools_refuse_a_host_not_in_allowed_hosts_naming_the_host(box: Box) -> None:
    for tool in WEB_TOOLS:
        result = await box.call(tool, _given(tool, "https://elsewhere.example.net/x"))
        assert result.error is not None and result.error.code == "tool.host_not_allowed", tool
        # Named, so the agent and the assistant can say which host to add.
        assert "elsewhere.example.net" in result.error.message, tool
    # A plain allowed host is still reached, so the refusal above is about the host.
    ok = await box.call("http.get", {"url": "https://example.com/status"})
    assert ok.output is not None and ok.output["status"] == 200
    assert [s.route for s in box.broker.seen] == [SITE]


async def test_web_fetch_follows_a_redirect_to_an_allowed_host_through_its_own_route(
    make_box: MakeBox,
) -> None:
    box = await _redirect_box(make_box)
    box.broker.route(
        SITE, [_redirect("/old", "https://docs.example.org/guide", 301), _redirect("/rel", "/")]
    )
    box.broker.route(
        DOCS,
        [
            Answer(
                "GET",
                "/guide",
                body="<title>Guide</title><p>Read me.</p>",
                headers={"Content-Type": "text/html"},
            )
        ],
    )
    moved = await box.call("web.fetch", {"url": "https://example.com/old"})
    assert moved.output is not None, moved.error
    assert moved.output["title"] == "Guide" and moved.output["text"] == "Read me."
    # Each hop is a new request on that host's own route, so the broker checks each one.
    assert [(s.route, s.method, s.path) for s in box.broker.seen] == [
        (SITE, "GET", "/old"),
        (DOCS, "GET", "/guide"),
    ]
    # A relative Location resolves against the URL of the hop that returned it.
    relative = await box.call("web.fetch", {"url": "https://example.com/rel"})
    assert relative.output is not None and relative.output["title"] == "Example Domain"
    assert [(s.route, s.path) for s in box.broker.seen[2:]] == [(SITE, "/rel"), (SITE, "/")]
    # http.get follows on a URL too, and drops the input's headers when the host changes.
    got = await box.call(
        "http.get", {"url": "https://example.com/old", "headers": {"X-Trace": "abc"}}
    )
    assert got.output is not None and got.output["status"] == 200
    first, second = box.broker.seen[-2:]
    assert first.headers.get("x-trace") == "abc" and "x-trace" not in second.headers
    assert second.route == DOCS


async def test_links_resolve_against_the_page_the_redirect_landed_on(make_box: MakeBox) -> None:
    """A relative link means the page it is on: the last hop, not the URL the agent gave."""
    box = await _redirect_box(make_box)
    box.broker.route(SITE, [_redirect("/old", "https://docs.example.org/guide/start", 301)])
    box.broker.route(
        DOCS,
        [
            Answer(
                "GET",
                "/guide/start",
                body='<a href="next">N</a>',
                headers={"Content-Type": "text/html"},
            )
        ],
    )
    moved = await box.call("web.fetch", {"url": "https://example.com/old"})
    assert moved.output is not None, moved.error
    assert moved.output["url"] == "https://example.com/old"
    assert moved.output["links"] == [{"text": "N", "url": "https://docs.example.org/guide/next"}]


async def test_web_fetch_refuses_a_redirect_to_a_host_not_allowed_and_never_contacts_it(
    make_box: MakeBox,
) -> None:
    """Negative control: each refused ``Location`` would be reachable if the box followed it
    (``EVIL`` has a broker route), so an empty record of it is the box's refusal."""
    box = await _redirect_box(make_box)
    refused = {
        "/evil": "https://evil.example.net/",
        "/literal": "http://169.254.169.254/latest/meta-data/",
        "/port": "https://docs.example.org:8443/guide",
        "/user": "https://user:pw@docs.example.org/guide",
        "/scheme": "file:///etc/passwd",
        "/fragment": "https://docs.example.org/guide#top",
        "/malformed": "http://[invalid/",
    }
    box.broker.route(SITE, [_redirect(path, location) for path, location in refused.items()])
    for tool in ("web.fetch", "http.get"):
        for path in refused:
            result = await box.call(tool, {"url": f"https://example.com{path}"})
            assert result.error is not None, (tool, path)
            assert (tool, path, result.error.code) == (tool, path, "tool.redirect_refused")
    assert {s.route for s in box.broker.seen} == {SITE}
    # Five redirects are followed; the sixth is refused and never contacted.
    chain = [_redirect(f"/hop{i}", f"/hop{i + 1}") for i in range(6)]
    box.broker.route(SITE, [*chain, Answer("GET", "/hop6", body="end")])
    box.broker.seen.clear()
    five = await box.call("http.get", {"url": "https://example.com/hop1"})
    assert five.output is not None and five.output["body"] == "end"
    assert len(box.broker.seen) == 6
    box.broker.seen.clear()
    six = await box.call("http.get", {"url": "https://example.com/hop0"})
    assert six.error is not None and six.error.code == "tool.redirect_refused"
    assert [s.path for s in box.broker.seen] == [f"/hop{i}" for i in range(6)]


async def test_http_request_never_follows_a_redirect(box: Box) -> None:
    box.broker.route(
        SITE,
        [
            Answer(
                "PUT",
                "/moved",
                status=308,
                body="",
                headers={"Location": "https://example.com/status"},
            )
        ],
    )
    result = await box.call("http.request", {"url": "https://example.com/moved", "method": "PUT"})
    assert result.output is not None and result.output["status"] == 308
    assert "location" not in result.output["headers"]
    assert [(s.method, s.path) for s in box.broker.seen] == [("PUT", "/moved")]


@contextmanager
def _slow_server(delay_s: float, chunks: int) -> Iterator[str]:
    """Answers every GET after ``delay_s``, then ``chunks`` bytes one per ``delay_s``; a request to
    ``/r`` is redirected to ``/``."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            time.sleep(delay_s)
            if self.path.endswith("/h"):
                # The status line, then one header line per delay_s, never ending the headers.
                self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                for i in range(chunks):
                    self.wfile.write(f"X-Slow-{i}: x\r\n".encode())
                    self.wfile.flush()
                    time.sleep(delay_s)
                return
            if self.path.endswith("/r"):
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(chunks))
            self.end_headers()
            for _ in range(chunks):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(delay_s)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/c/free.slow.example.com"
    finally:
        server.shutdown()
        server.server_close()


async def test_web_tools_stop_at_their_size_and_time_caps(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Size: web.fetch reads at most 2 MiB of page and returns at most 200,000 characters;
    # http.get returns at most 1 MiB of body. Both say they were cut.
    box.broker.route(SITE, [Answer("GET", "/big", body="a" * (3 * 1024 * 1024))])
    page = await box.call("web.fetch", {"url": "https://example.com/big"})
    assert page.output is not None and page.output["truncated"] is True
    assert page.output["text"][:200_000] == "a" * 200_000
    assert page.output["text"][200_000:].startswith("\n\n[truncated: ")
    body = await box.call("http.get", {"url": "https://example.com/big"})
    assert body.output is not None and body.output["truncated"] is True
    assert len(body.output["body"]) == 1024 * 1024
    # Time: one deadline for the whole call. The tools run as box processes with the real 60 s,
    # so the shared code is run here with a short one.
    monkeypatch.setattr(_route, "TIMEOUT_S", 0.6)
    with _slow_server(0.25, 20) as base:
        monkeypatch.setenv(_route.env_name("free.slow.example.com"), base)
        started = time.monotonic()
        # A body that trickles in for 5 s is cut off at the deadline...
        with pytest.raises(_route.Failure) as trickle:
            _route.get_following("https://slow.example.com/")
        assert trickle.value.oaf_error_code == "broker.upstream_unreachable"
        assert time.monotonic() - started < 2.0
    with _slow_server(0.4, 0) as base:
        monkeypatch.setenv(_route.env_name("free.slow.example.com"), base)
        # ...and a redirect's hops share it: each hop alone is within 0.6 s, the two are not.
        started = time.monotonic()
        with pytest.raises(_route.Failure) as hops:
            _route.get_following("https://slow.example.com/r")
        assert hops.value.oaf_error_code == "broker.upstream_unreachable"
        assert time.monotonic() - started < 2.0
    with _slow_server(0.25, 20) as base:
        monkeypatch.setenv(_route.env_name("free.slow.example.com"), base)
        # Headers that trickle in are cut off too: each line is well within a socket timeout.
        started = time.monotonic()
        with pytest.raises(_route.Failure) as headers:
            _route.get_following("https://slow.example.com/h")
        assert headers.value.oaf_error_code == "broker.upstream_unreachable"
        assert time.monotonic() - started < 2.0


async def test_http_request_json_body_sets_content_type_and_refuses_both_body_and_json(
    box: Box,
) -> None:
    box.broker.route(SITE, [Answer("POST", "/api/items", status=201, body={"id": 7})])
    payload = {"name": "café", "tags": ["a", "b"], "n": 1}
    made = await box.call(
        "http.request", {"url": "https://example.com/api/items", "method": "POST", "json": payload}
    )
    assert made.output is not None and made.output["status"] == 201, made.error
    sent = box.broker.seen[-1]
    assert sent.headers["content-type"] == "application/json"
    assert json.loads(sent.body) == payload
    # A content type the input sets is kept.
    await box.call(
        "http.request",
        {
            "url": "https://example.com/api/items",
            "method": "POST",
            "json": [1],
            "headers": {"Content-Type": "application/vnd.api+json"},
        },
    )
    assert box.broker.seen[-1].headers["content-type"] == "application/vnd.api+json"
    # null is a JSON value and is sent as one.
    await box.call(
        "http.request", {"url": "https://example.com/api/items", "method": "POST", "json": None}
    )
    assert box.broker.seen[-1].body == b"null"
    count = len(box.broker.seen)
    both = await box.call(
        "http.request",
        {"url": "https://example.com/api/items", "method": "POST", "json": {}, "body": "x"},
    )
    assert both.error is not None and both.error.code == "tool.input_invalid"
    too_big = await box.call(
        "http.request",
        {"url": "https://example.com/api/items", "method": "POST", "json": "x" * (1024 * 1024)},
    )
    assert too_big.error is not None and too_big.error.code == "tool.input_invalid"
    assert len(box.broker.seen) == count


async def test_web_tool_results_are_untrusted_success_or_error(box: Box) -> None:
    successes = {
        "web.fetch": {"url": "https://example.com/"},
        "http.get": {"url": "https://example.com/status"},
        "http.request": {"url": "https://example.com/hooks/build", "method": "POST"},
        "rss.read": {"url": "https://feeds.example.org/news.xml"},
    }
    assert set(successes) == set(WEB_TOOLS)
    for tool, given in successes.items():
        ok = await box.call(tool, given)
        assert (tool, ok.error, ok.untrusted) == (tool, None, True)
        # Refused in the box before any route is used: still untrusted.
        failed = await box.call(tool, _given(tool, "https://10.0.0.5/"))
        assert failed.error is not None and (tool, failed.untrusted) == (tool, True)
    assert {s.route for s in box.broker.seen} <= {SITE, FEEDS, HTTP}


def test_a_tls_handshake_that_never_finishes_is_cut_at_the_deadline() -> None:
    """The TLS socket is watched before its handshake: the watchdog has it while the server is
    silent, and cutting it ends the handshake at once rather than at its socket timeout."""
    import socket
    import ssl

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    sink: list[socket.socket] = []
    failed: list[BaseException] = []

    def connect() -> None:
        _route._SOCKETS.sink = sink
        connection = _route._WatchedHTTPS(
            "127.0.0.1", port, timeout=30, context=ssl.create_default_context()
        )
        try:
            connection.connect()
        except BaseException as exc:  # the cut handshake
            failed.append(exc)

    try:
        worker = threading.Thread(target=connect, daemon=True)
        worker.start()
        accepted, _ = listener.accept()  # a server that never answers the ClientHello
        deadline = time.monotonic() + 5
        while not sink and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(sink) == 1 and isinstance(sink[0], ssl.SSLSocket)
        started = time.monotonic()
        _route._cut(sink, [])
        worker.join(5)
        assert not worker.is_alive() and time.monotonic() - started < 2.0
        assert failed and isinstance(failed[0], OSError)
        accepted.close()
    finally:
        listener.close()


async def test_a_cut_page_says_so_in_its_text_with_the_numbers(box: Box) -> None:
    """OpenAgenticFramework#758: the model is told plainly that it got part of the page, how much,
    and of how much -- ``truncated: true`` alone was easy to miss."""
    text = "Université de Zürich, " * 12_000  # 264,000 characters of text, read whole
    box.broker.route(
        SITE,
        [
            Answer("GET", "/long", body=text, headers={"Content-Type": "text/plain"}),
            Answer("GET", "/short", body="a short page", headers={"Content-Type": "text/plain"}),
            Answer("GET", "/huge", body="a" * (3 * 1024 * 1024)),
        ],
    )
    long = await box.call("web.fetch", {"url": "https://example.com/long"})
    assert long.output is not None and long.output["truncated"] is True
    shown, marker = long.output["text"][:200_000], long.output["text"][200_000:]
    assert shown == text[:200_000]
    assert marker == (
        "\n\n[truncated: this is the first 200000 of 264000 characters of the page's text; "
        "the rest was not returned]"
    )
    short = await box.call("web.fetch", {"url": "https://example.com/short"})
    assert short.output is not None
    assert (short.output["text"], short.output["truncated"]) == ("a short page", False)
    # A page over the 2 MiB download cap: its full length is unknown, and the text says that.
    huge = await box.call("web.fetch", {"url": "https://example.com/huge"})
    assert huge.output is not None and huge.output["truncated"] is True
    assert huge.output["text"][200_000:] == (
        "\n\n[truncated: this is the first 200000 characters of the page's text; the page is "
        "larger than 2097152 bytes and only its first 2097152 bytes were read]"
    )
