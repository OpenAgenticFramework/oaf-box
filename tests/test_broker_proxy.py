# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``BrokerProxy``: a lease token in, the broker token out, and nothing else forwarded.

The upstream here is a real HTTP server standing for the broker; it records what it received, so
each refusal test first lands one good request and then shows the refused one did not join it.
Every token is planted.
"""

import http.client
import json
import select
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import pytest
from pydantic import SecretStr

from oaf_box.broker_proxy import BrokerProxy

BROKER_TOKEN = "oaf-broker-planted-proxy-0123456789"


@dataclass
class Seen:
    method: str
    path: str
    headers: list[tuple[str, str]]
    body: bytes


@dataclass
class Upstream:
    url: str
    seen: list[Seen] = field(default_factory=list)


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    record: list[Seen] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _any(self) -> None:
            if "chunked" in self.headers.get("Transfer-Encoding", ""):
                body = b""
                while size := int(self.rfile.readline().strip() or b"0", 16):
                    body += self.rfile.read(size)
                    self.rfile.readline()
                self.rfile.readline()
            else:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
            record.append(Seen(self.command, self.path, list(self.headers.items()), body))
            answer = json.dumps({"path": self.path, "size": len(body)}).encode()
            self.send_response(207)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Upstream", "yes")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        do_GET = do_POST = do_PUT = _any

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield Upstream(f"http://127.0.0.1:{server.server_address[1]}", record)
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def proxy(upstream: Upstream) -> Iterator[BrokerProxy]:
    made = BrokerProxy(upstream.url)
    try:
        yield made
    finally:
        made.close()


def _send(
    url: str,
    method: str = "GET",
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    chunked: bool = False,
) -> tuple[int, dict[str, str], bytes]:
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    conn.putrequest(method, target, skip_accept_encoding=True)
    for name, value in (headers or {}).items():
        conn.putheader(name, value)
    if chunked:
        conn.putheader("Transfer-Encoding", "chunked")
    elif body is not None:
        conn.putheader("Content-Length", str(len(body)))
    conn.endheaders()
    if chunked and body is not None:
        for i in range(0, len(body), 7):
            piece = body[i : i + 7]
            conn.send(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
        conn.send(b"0\r\n\r\n")
    elif body is not None:
        conn.send(body)
    answer = conn.getresponse()
    data = answer.read()
    conn.close()
    return answer.status, {k.lower(): v for k, v in answer.getheaders()}, data


def _code(body: bytes) -> str:
    return str(json.loads(body)["error"]["code"])


def _bearer(token: SecretStr) -> dict[str, str]:
    return {"Authorization": f"Bearer {token.get_secret_value()}"}


def test_a_lease_token_is_swapped_for_the_broker_token_and_the_answer_relayed(
    proxy: BrokerProxy, upstream: Upstream
) -> None:
    routes = {"conn_a.github_api": f"{upstream.url}/c/conn_a.github_api"}
    with proxy.lease(SecretStr(BROKER_TOKEN), routes) as lease:
        assert lease.token.get_secret_value() != BROKER_TOKEN
        base = lease.urls["conn_a.github_api"]
        assert base == f"{proxy.base_url}/c/conn_a.github_api"
        status, headers, body = _send(
            f"{base}/repos/acme/demo/pulls?state=open&head=a%2Fb",
            "POST",
            headers=_bearer(lease.token) | {"X-GitHub-Api-Version": "2022-11-28"},
            body=b'{"title": "x"}',
        )
    assert status == 207 and headers["x-upstream"] == "yes"
    assert json.loads(body) == {
        "path": "/c/conn_a.github_api/repos/acme/demo/pulls?state=open&head=a%2Fb",
        "size": 14,
    }
    (seen,) = upstream.seen
    assert (seen.method, seen.body) == ("POST", b'{"title": "x"}')
    sent = {k.lower(): v for k, v in seen.headers}
    # Exactly the broker token, once; the lease token went nowhere.
    assert [v for k, v in seen.headers if k.lower() == "authorization"] == [
        f"Bearer {BROKER_TOKEN}"
    ]
    assert lease.token.get_secret_value() not in json.dumps(seen.headers)
    assert sent["x-github-api-version"] == "2022-11-28"


def test_x_api_key_and_a_chunked_body_are_carried(proxy: BrokerProxy, upstream: Upstream) -> None:
    routes = {"prov.x": f"{upstream.url}/c/prov.x"}
    with proxy.lease(SecretStr(BROKER_TOKEN), routes) as lease:
        status, _, body = _send(
            f"{lease.urls['prov.x']}/v1/thing",
            "PUT",
            headers={"x-api-key": lease.token.get_secret_value()},
            body=b"0123456789abcdefghijklmnopqrstuvwxyz",
            chunked=True,
        )
    assert status == 207 and json.loads(body)["size"] == 36
    (seen,) = upstream.seen
    assert seen.body == b"0123456789abcdefghijklmnopqrstuvwxyz"
    assert [v for k, v in seen.headers if k.lower() == "x-api-key"] == [BROKER_TOKEN]


def test_a_lease_token_is_refused_once_its_call_has_ended(
    proxy: BrokerProxy, upstream: Upstream
) -> None:
    routes = {"r.one": f"{upstream.url}/c/r.one"}
    with proxy.lease(SecretStr(BROKER_TOKEN), routes) as lease:
        url = f"{lease.urls['r.one']}/x"
        assert _send(url, headers=_bearer(lease.token))[0] == 207  # live: forwarded
        assert proxy.live_leases() == 1
    assert proxy.live_leases() == 0
    status, _, body = _send(url, headers=_bearer(lease.token))
    assert (status, _code(body)) == (401, "broker.token_invalid")
    assert len(upstream.seen) == 1  # the refused one never reached the broker


def test_a_lease_reaches_only_its_own_routes(proxy: BrokerProxy, upstream: Upstream) -> None:
    token = SecretStr(BROKER_TOKEN)
    mine = {"r.mine": f"{upstream.url}/c/r.mine"}
    theirs = {"r.theirs": f"{upstream.url}/c/r.theirs"}
    with proxy.lease(token, mine) as one, proxy.lease(token, theirs) as two:
        assert one.token.get_secret_value() != two.token.get_secret_value()
        assert _send(f"{one.urls['r.mine']}/x", headers=_bearer(one.token))[0] == 207
        for target in (f"{two.urls['r.theirs']}/x", f"{proxy.base_url}/c/r.absent/x"):
            status, _, body = _send(target, headers=_bearer(one.token))
            assert (status, _code(body)) == (403, "broker.destination_not_bound")
    assert [s.path for s in upstream.seen] == ["/c/r.mine/x"]


def test_a_wildcard_lease_reaches_any_free_host_by_name(
    proxy: BrokerProxy, upstream: Upstream
) -> None:
    """OpenAgenticFramework#55: a lease on ``free.*`` reaches ``free.<host>`` for any plain host
    name, on the broker, with the broker token; the broker decides the host by the run's mode."""
    token = SecretStr(BROKER_TOKEN)
    with proxy.lease(token, {"free.*": f"{upstream.url}/c/free.*"}) as lease:
        assert lease.urls["free.*"] == f"{proxy.base_url}/c/free.*"
        target = f"{proxy.base_url}/c/free.news.example.org/x?a=1"
        assert _send(target, headers=_bearer(lease.token))[0] == 207
    (seen,) = upstream.seen
    assert seen.path == "/c/free.news.example.org/x?a=1"
    assert ("Authorization", f"Bearer {BROKER_TOKEN}") in seen.headers


@pytest.mark.parametrize(
    "route",
    [
        "free.*",
        "free..x",
        "free.10.0.0.1",
        "free.Example.com",
        "free.example.com.",
        "free.-x.example",
        "free.",
        "free.%2A",
        "conn_1.http",
    ],
)
def test_a_wildcard_lease_reaches_nothing_but_a_free_host(
    proxy: BrokerProxy, upstream: Upstream, route: str
) -> None:
    token = SecretStr(BROKER_TOKEN)
    with proxy.lease(token, {"free.*": f"{upstream.url}/c/free.*"}) as lease:
        status, _, body = _send(f"{proxy.base_url}/c/{route}/x", headers=_bearer(lease.token))
    assert (status, _code(body)) == (403, "broker.destination_not_bound")
    assert upstream.seen == []


def test_a_lease_without_the_wildcard_reaches_only_its_hosts(
    proxy: BrokerProxy, upstream: Upstream
) -> None:
    token = SecretStr(BROKER_TOKEN)
    with proxy.lease(token, {"free.a.example": f"{upstream.url}/c/free.a.example"}) as lease:
        assert _send(f"{proxy.base_url}/c/free.a.example/x", headers=_bearer(lease.token))[0] == 207
        status, _, body = _send(
            f"{proxy.base_url}/c/free.b.example/x", headers=_bearer(lease.token)
        )
        assert (status, _code(body)) == (403, "broker.destination_not_bound")
    assert [s.path for s in upstream.seen] == ["/c/free.a.example/x"]


@pytest.mark.parametrize(
    "rest",
    [
        "/../r.theirs/x",
        "/a/%2e%2e/%2E%2E/r.theirs",
        "/a/%252e%252e/r.theirs",
        "/a%2f..%2fr.theirs",
        "/a/./b",
        "/a\\b",
        "/a#frag",
    ],
)
def test_a_dot_segment_however_encoded_is_refused(
    proxy: BrokerProxy, upstream: Upstream, rest: str
) -> None:
    routes = {"r.mine": f"{upstream.url}/c/r.mine"}
    with proxy.lease(SecretStr(BROKER_TOKEN), routes) as lease:
        assert _send(f"{lease.urls['r.mine']}/ok", headers=_bearer(lease.token))[0] == 207
        parts = urlsplit(proxy.base_url)
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
        conn.putrequest("GET", f"/c/r.mine{rest}", skip_host=False, skip_accept_encoding=True)
        conn.putheader("Authorization", f"Bearer {lease.token.get_secret_value()}")
        conn.endheaders()
        answer = conn.getresponse()
        body = answer.read()
        conn.close()
    assert (answer.status, _code(body)) == (400, "broker.path_refused")
    assert [s.path for s in upstream.seen] == ["/c/r.mine/ok"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": f"Bearer {BROKER_TOKEN}"},  # the broker token itself is not a lease
        {"Authorization": "Basic eDp5"},
        {"Authorization": "Bearer not-a-lease"},
    ],
    ids=["none", "broker-token", "basic", "unknown"],
)
def test_a_request_without_one_live_lease_token_is_refused(
    proxy: BrokerProxy, upstream: Upstream, headers: dict[str, str]
) -> None:
    routes = {"r.mine": f"{upstream.url}/c/r.mine"}
    with proxy.lease(SecretStr(BROKER_TOKEN), routes) as lease:
        url = f"{lease.urls['r.mine']}/x"
        assert _send(url, headers=_bearer(lease.token))[0] == 207
        status, _, body = _send(url, headers=headers)
        # The lease token beside a second, different credential is refused too.
        both = _send(url, headers=_bearer(lease.token) | {"x-api-key": "something-else"})
    assert (status, _code(body)) == (401, "broker.token_invalid")
    assert (both[0], _code(both[2])) == (401, "broker.token_invalid")
    assert len(upstream.seen) == 1


def test_an_unreachable_broker_is_a_502_with_the_kernel_code() -> None:
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        port = spare.getsockname()[1]
    gone = BrokerProxy(f"http://127.0.0.1:{port}")
    routes = {"r.gone": f"http://127.0.0.1:{port}/c/r.gone"}
    try:
        with gone.lease(SecretStr(BROKER_TOKEN), routes) as lease:
            status, _, body = _send(f"{lease.urls['r.gone']}/x", headers=_bearer(lease.token))
    finally:
        gone.close()
    assert (status, _code(body)) == (502, "broker.upstream_unreachable")


@pytest.mark.parametrize(
    ("elsewhere", "why"),
    [
        ("http://127.0.0.2:{port}/c/r", "this proxy's broker"),  # another host
        ("http://127.0.0.1:1/c/r", "this proxy's broker"),  # another port
        ("https://127.0.0.1:{port}/c/r", "this proxy's broker"),  # another scheme
        ("http://user@127.0.0.1:{port}/c/r", "plain http"),  # user information
        ("file:///etc/passwd", "plain http"),
    ],
)
def test_a_lease_on_a_route_off_the_broker_is_refused(
    proxy: BrokerProxy, upstream: Upstream, elsewhere: str, why: str
) -> None:
    """The proxy forwards only to the broker it was built for: whatever a caller derived a route
    from, a lease on any other origin is refused before a token exists, so the broker token can
    never be sent anywhere else."""
    port = upstream.url.rsplit(":", 1)[1]
    good = {"r.ok": f"{upstream.url}/c/r.ok"}
    with proxy.lease(SecretStr(BROKER_TOKEN), good) as lease:  # the broker's own: accepted
        assert _send(f"{lease.urls['r.ok']}/x", headers=_bearer(lease.token))[0] == 207
    with (
        pytest.raises(ValueError, match=why),
        proxy.lease(SecretStr(BROKER_TOKEN), {**good, "r.bad": elsewhere.format(port=port)}),
    ):
        pass
    assert proxy.live_leases() == 0
    assert len(upstream.seen) == 1


def test_a_lease_needs_a_token_and_plain_route_names(proxy: BrokerProxy) -> None:
    with pytest.raises(ValueError), proxy.lease(SecretStr(""), {"r": "http://x/c/r"}):
        pass
    with pytest.raises(ValueError), proxy.lease(SecretStr(BROKER_TOKEN), {"a/b": "http://x"}):
        pass
    assert proxy.live_leases() == 0


@pytest.mark.parametrize(
    "framing",
    [
        b"zz\r\nabc\r\n0\r\n\r\n",  # not hex
        b"-5\r\nabcde\r\n0\r\n\r\n",  # negative
        b"3\nabc\r\n0\r\n\r\n",  # no CR
        b"3\r\nabcXY0\r\n\r\n",  # no CRLF after the chunk
        b"123456789\r\n",  # too many digits
    ],
)
def test_a_malformed_chunked_body_is_refused_and_nothing_is_forwarded(
    proxy: BrokerProxy, upstream: Upstream, framing: bytes
) -> None:
    routes = {"r.mine": f"{upstream.url}/c/r.mine"}
    with proxy.lease(SecretStr(BROKER_TOKEN), routes) as lease:
        url = f"{lease.urls['r.mine']}/x"
        assert _send(url, "POST", headers=_bearer(lease.token), body=b"abc", chunked=True)[0] == 207
        parts = urlsplit(proxy.base_url)
        with socket.create_connection((parts.hostname, parts.port), timeout=10) as raw:
            raw.sendall(
                b"POST /c/r.mine/x HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
                + f"Authorization: Bearer {lease.token.get_secret_value()}\r\n\r\n".encode()
                + framing
            )
            answer = b""
            while chunk := raw.recv(65536):  # the proxy closes after its answer
                answer += chunk
    assert answer.startswith(b"HTTP/1.1 400"), answer[:40]
    assert b"broker.request_form_refused" in answer
    assert len(upstream.seen) == 1  # only the good one


def test_a_request_still_being_forwarded_ends_with_its_lease(
    proxy: BrokerProxy, upstream: Upstream
) -> None:
    """A shell holding a live lease token cannot keep a forward going past the call: when the
    lease ends, the client connection of a request still in flight is shut."""
    routes = {"r.mine": f"{upstream.url}/c/r.mine"}
    parts = urlsplit(proxy.base_url)
    with proxy.lease(SecretStr(BROKER_TOKEN), routes) as lease:
        raw = socket.create_connection((parts.hostname, parts.port), timeout=10)
        raw.sendall(
            b"POST /c/r.mine/x HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n"
            + f"Authorization: Bearer {lease.token.get_secret_value()}\r\n\r\n".encode()
            + b"0123456789"  # 10 of the 100 bytes, then nothing
        )
        for _ in range(200):  # the forward has started: the proxy holds the connection
            if proxy._grants and any(g.live for g in proxy._grants.values()):
                break
            time.sleep(0.01)
        assert any(g.live for g in proxy._grants.values()), "the forward never started"
    started = time.monotonic()
    try:
        ended = raw.recv(65536)  # the proxy shut it: end of stream, or an error answer
    except ConnectionResetError:
        ended = b""
    finally:
        raw.close()
    assert time.monotonic() - started < 5
    assert b"HTTP/1.1 2" not in ended


def test_ending_a_lease_closes_the_forward_to_a_slow_broker() -> None:
    """A request the broker is still working on when the call ends: the proxy shuts its connection
    to the broker (the broker sees it closed, and no answer goes back), and the client's."""
    arrived, closed = threading.Event(), threading.Event()

    class Slow(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            arrived.set()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:  # working on it; is the proxy still there?
                ready, _, _ = select.select([self.connection], [], [], 0.05)
                if ready and self.connection.recv(1, socket.MSG_PEEK) == b"":
                    closed.set()
                    return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    broker = f"http://127.0.0.1:{server.server_address[1]}"
    proxy = BrokerProxy(broker)
    answers: list[Any] = []
    try:
        with proxy.lease(SecretStr(BROKER_TOKEN), {"r.slow": f"{broker}/c/r.slow"}) as lease:

            def call() -> None:
                try:
                    answers.append(
                        _send(
                            f"{lease.urls['r.slow']}/act",
                            "POST",
                            headers=_bearer(lease.token),
                            body=b"do it",
                        )
                    )
                except (OSError, http.client.HTTPException) as cut:
                    answers.append(cut)

            client = threading.Thread(target=call)
            client.start()
            assert arrived.wait(10), "the request never reached the broker"
        ended = time.monotonic()
        assert closed.wait(5), "the broker's connection stayed open after the lease ended"
        assert time.monotonic() - ended < 5
        client.join(10)
    finally:
        proxy.close()
        server.shutdown()
        server.server_close()
    (answer,) = answers
    assert not (isinstance(answer, tuple) and answer[0] == 200)  # no answer from the broker
