# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The broker proxy: a child process reaches the broker without ever holding the broker token.

A box reaches the outside only through broker routes, and the broker accepts only the box's broker
token. The agent's shell runs as the box's one user, so any process the box starts (a git command,
a package tool) is readable through ``/proc/<pid>/environ`` while it runs. Giving such a child the
broker token would show the token to the shell for as long as the child runs (oaf-engines#133). So
no child is given it. Each call takes a **lease** here instead:

* ``BrokerProxy.lease(broker_token, routes)`` gives a random token of its own (``Lease.token``)
  and, for each of the call's routes, a base URL on this proxy, ``http://127.0.0.1:<port>/c/<route>``.
  The path shape is the broker's, so a tool still reads its route's name from the URL.
* The proxy forwards **only to the broker**: its origin (``broker_url``'s scheme, host and port)
  is fixed at construction, and a lease on a route whose base URL is anywhere else is refused
  (``ValueError``). So whatever a caller derives a route from, the broker token goes nowhere but
  the broker.
* The proxy forwards a request only if it carries a **live** lease token in ``Authorization:
  Bearer`` or ``x-api-key`` (the two headers the broker reads a token from). The route must belong
  to **that** lease (one on ``free.*`` holds every ``free.<host>`` of a plain host name, and never
  ``free.*`` itself; OpenAgenticFramework#55), and the path must hold no dot segment, however it is
  percent-encoded. It then puts the lease's broker token in place of the lease token, sends the
  request to the route's real base URL, and streams the answer back (the broker's transfer coding
  undone). The broker strips the token from what it answers. Anything else is refused here with the
  kernel's error body (``broker.token_invalid`` 401, ``broker.destination_not_bound`` 403,
  ``broker.path_refused`` or ``broker.request_form_refused`` 400) and never forwarded.
* The lease ends with the ``with`` block, whether the call finished, failed or was killed. A lease
  token is refused from then on.

The proxy is a thread of the process that holds the broker token, and **only the engine harness
starts one** (oaf-engines), which is non-dumpable (oaf-engines#134). So the broker token stays in
memory no other process of the box can read. Nothing in this package starts a proxy: the
executor, the built-in tools and the box agent listen on nothing (SPEC security rule 5). The class
lives here because the two kinds of child it serves are started here (``BoxToolRunner``,
``PullRequestOpener``), and this package's tests drive it against the kernel's fake broker with a
real ``git``.

**What this does not cover.** While a call runs, its lease token is in the child's environment, so
the shell can read it and use it **through this proxy**. That reaches **that call's routes only**,
and only **until the call ends**. It is never the broker token, never another route, and never
anything after the call: when the lease ends, a request still being forwarded has its
connection to the broker and its client's connection shut, and no new one starts. A request the
broker had already received whole before then may still take effect there; only its answer is
lost.
A separate user for the shell (oaf-engines#133, option C) is the boundary that would close this.

Nothing here logs a header, a body or a token.
"""

import hashlib
import json
import re
import secrets
import socket
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import SplitResult, unquote, urlsplit

from pydantic import SecretStr

from oaf_box.broker_access import Lease

__all__ = ["BrokerProxy", "origin_of"]

#: The path prefix of every route, here as at the broker (M10 ``/c/<route>``).
ROUTE_PREFIX = "/c/"
#: A credential-free route's prefix, and the route that stands for every such host.
_FREE = "free."
_WILDCARD = "free.*"
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})+$")
#: How long the proxy waits on the broker's socket: generous, the call's own timeout ends the call.
_UPSTREAM_TIMEOUT_S = 600.0
#: Chunked bodies held in memory at one time (each up to MAX_CHUNKED_BYTES).
_CHUNKED_AT_ONCE = 2
_CHUNK = 64 * 1024
#: The largest chunked request body forwarded (read whole first). A push sends its length.
MAX_CHUNKED_BYTES = 64 * 1024 * 1024
_CLIENT_IDLE_S = 60.0
_HEX = re.compile(rb"[0-9A-Fa-f]{1,8}")
_DECODE_ROUNDS = 3
_TOKEN_HEADERS = ("authorization", "x-api-key")
# Never forwarded in either direction: they describe one hop, or this proxy sets them itself.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
        "expect",
    }
)


@dataclass(frozen=True, eq=False)
class _Grant:
    broker_token: SecretStr = field(repr=False)
    routes: Mapping[str, str]  # route name to the route's real base URL
    #: The client connections being forwarded under this lease: closed when it ends.
    live: set[socket.socket] = field(default_factory=set, repr=False)
    #: Their connections to the broker: closed when it ends too.
    upstream: set[socket.socket] = field(default_factory=set, repr=False)


class _Refusal(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class BrokerProxy:
    """A loopback forwarder that swaps a lease token for the broker token (module docstring)."""

    def __init__(self, broker_url: str) -> None:
        self._origin = origin_of(broker_url)
        self._grants: dict[bytes, _Grant] = {}
        self._lock = threading.Lock()
        self._buffering = threading.BoundedSemaphore(_CHUNKED_AT_ONCE)
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.proxy = self
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="oaf-broker-proxy", daemon=True
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}"

    @contextmanager
    def lease(self, broker_token: SecretStr, routes: Mapping[str, str]) -> Iterator[Lease]:
        """A lease on ``routes`` (route name to its real base URL) for the ``with`` block."""
        for name in routes:
            if not name or "/" in name or name != name.strip() or name in (".", ".."):
                raise ValueError("a route name is one path segment")
        if not broker_token.get_secret_value():
            raise ValueError("a lease needs the broker token it stands in for")
        for base in routes.values():
            if origin_of(base) != self._origin:
                raise ValueError("a route of the lease is not on this proxy's broker")
        token = secrets.token_urlsafe(32)
        key = _key(token)
        grant = _Grant(broker_token, {n: b.rstrip("/") for n, b in routes.items()})
        with self._lock:
            self._grants[key] = grant
        try:
            yield Lease(
                SecretStr(token), {n: f"{self.base_url}{ROUTE_PREFIX}{n}" for n in grant.routes}
            )
        finally:
            with self._lock:
                self._grants.pop(key, None)
                live = list(grant.live)
                upstream = list(grant.upstream)
            # A request still being forwarded ends with the lease, on both sides: its connection to
            # the broker is shut (a body not yet wholly sent never arrives whole, and no answer
            # comes back), and so is the client's. No new request to the broker starts under it:
            # each one checks the lease is still open as it registers, under the same lock.
            for conn in (*upstream, *live):
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def live_leases(self) -> int:
        """How many leases are open (for tests: every call returns its lease)."""
        with self._lock:
            return len(self._grants)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # --- one request -----------------------------------------------------------------------

    def _grant_for(self, headers: list[tuple[str, str]]) -> tuple[_Grant, str]:
        presented = _presented(headers)
        if len(presented) != 1:
            raise _Refusal(401, "broker.token_invalid")
        (token,) = presented
        with self._lock:
            grant = self._grants.get(_key(token))
        if grant is None:
            raise _Refusal(401, "broker.token_invalid")
        return grant, token

    def _forward(self, handler: "_Handler") -> None:
        headers = list(handler.headers.items())
        grant, token = self._grant_for(headers)
        with self._lock:
            if self._grants.get(_key(token)) is not grant:
                raise _Refusal(401, "broker.token_invalid")  # it ended in between
            grant.live.add(handler.connection)
        try:
            self._forward_granted(handler, grant, token, headers)
        finally:
            with self._lock:
                grant.live.discard(handler.connection)

    def _forward_granted(
        self, handler: "_Handler", grant: _Grant, token: str, headers: list[tuple[str, str]]
    ) -> None:
        route, rest = _split_target(handler.path)
        base = _base_for(grant.routes, route)
        if base is None:
            raise _Refusal(403, "broker.destination_not_bound")
        sent = _swapped(headers, token, grant.broker_token.get_secret_value())
        length = handler.headers.get("Content-Length")
        chunked = "chunked" in handler.headers.get("Transfer-Encoding", "").lower()
        if length is not None and not chunked:
            try:
                size = int(length)
            except ValueError:
                raise _Refusal(400, "broker.request_form_refused") from None
            if size < 0:
                raise _Refusal(400, "broker.request_form_refused")
            sent.append(("Content-Length", str(size)))
            body: Iterator[bytes] | None = _fixed(handler, size) if size else None
        elif chunked:
            # Read whole and checked before anything is sent, so a malformed body is refused
            # rather than half forwarded; then sent with its length. At most _CHUNKED_AT_ONCE
            # bodies are held at a time, so memory stays bounded however many are sent.
            if not self._buffering.acquire(timeout=_CLIENT_IDLE_S):
                raise _Refusal(503, "broker.rate_limited")
            try:
                whole = _dechunked(handler)
            finally:
                self._buffering.release()
            sent.append(("Content-Length", str(len(whole))))
            body = iter((whole,)) if whole else None
        else:
            body = None
        target = urlsplit(base + rest)
        connection_type = HTTPSConnection if target.scheme == "https" else HTTPConnection
        up = connection_type(target.hostname or "", target.port, timeout=_UPSTREAM_TIMEOUT_S)
        try:
            up.connect()
        except TimeoutError:
            raise _Refusal(504, "broker.upstream_timeout") from None
        except OSError:
            raise _Refusal(502, "broker.upstream_unreachable") from None
        assert up.sock is not None
        with self._lock:
            if not any(g is grant for g in self._grants.values()):
                up.close()
                raise _Refusal(401, "broker.token_invalid")  # the lease ended meanwhile
            grant.upstream.add(up.sock)
        try:
            self._exchange(handler, up, target, sent, body)
        finally:
            with self._lock:
                grant.upstream.discard(up.sock)
            up.close()

    @staticmethod
    def _exchange(
        handler: "_Handler",
        up: HTTPConnection,
        target: SplitResult,
        sent: list[tuple[str, str]],
        body: Iterator[bytes] | None,
    ) -> None:
        """One request to the broker on ``up`` and its answer streamed back, read as raw bytes
        but for the broker's transfer coding, which is undone (the client gets a close-delimited
        answer, or the broker's own length)."""
        path = (target.path or "/") + (f"?{target.query}" if target.query else "")
        try:
            up.putrequest(handler.command, path, skip_accept_encoding=True)
            for name, value in sent:
                up.putheader(name, value)
            up.endheaders()
            for chunk in body or ():
                up.send(chunk)
            answer = up.getresponse()
        except TimeoutError:
            raise _Refusal(504, "broker.upstream_timeout") from None
        except (OSError, HTTPException):
            raise _Refusal(502, "broker.upstream_unreachable") from None
        handler.answering = True
        handler.send_response(answer.status)
        chunked = "chunked" in (answer.getheader("Transfer-Encoding") or "").lower()
        for name, value in answer.getheaders():
            lname = name.lower()
            if lname not in _HOP_BY_HOP or (lname == "content-length" and not chunked):
                handler.send_header(name, value)
        handler.send_header("Connection", "close")
        handler.end_headers()
        if handler.command == "HEAD":
            return
        while data := answer.read1(_CHUNK):
            handler.wfile.write(data)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    proxy: BrokerProxy

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Server
    #: Seconds a client may leave its connection silent (a stalled body) before it is closed.
    timeout = _CLIENT_IDLE_S
    answering = False

    def _handle(self) -> None:
        self.close_connection = True
        try:
            self.server.proxy._forward(self)
        except _Refusal as refusal:
            self._refuse(refusal.status, refusal.code)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001 - a client that broke off or stalled, or a lease shut
            # Never a traceback on the harness's stderr. Before the answer has started, the client
            # is told; after, the connection is closed mid-answer and the client sees it cut.
            if not self.answering:
                self._refuse(502, "broker.upstream_unreachable")

    def _refuse(self, status: int, code: str) -> None:
        body = json.dumps(
            {"error": {"code": code, "message": "refused by the box's broker proxy"}}
        ).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Nothing is logged: a request line can carry a query an upstream reads."""


def origin_of(url: str) -> str:
    """``scheme://host:port`` of ``url``, lower-cased, the port made explicit; ``ValueError`` for
    anything that is not a plain ``http(s)`` URL with a host and no user information."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        raise ValueError("a route's address must be a plain http(s) URL")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"{parts.scheme}://{parts.hostname.lower()}:{port}"


def _key(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _presented(headers: list[tuple[str, str]]) -> set[str]:
    """Every distinct value in the token headers, ``Bearer`` taken off ``Authorization`` (the
    broker's own rule)."""
    found: set[str] = set()
    for name, value in headers:
        lname = name.lower()
        if lname not in _TOKEN_HEADERS:
            continue
        candidate = value.strip()
        if lname == "authorization":
            scheme, _, rest = candidate.partition(" ")
            if scheme.lower() != "bearer":
                found.add(candidate)  # another scheme: never a lease token, refused
                continue
            candidate = rest.strip()
        if candidate:
            found.add(candidate)
    return found


def _swapped(
    headers: list[tuple[str, str]], token: str, broker_token: str
) -> list[tuple[str, str]]:
    """The request's headers for the broker: no hop-by-hop header, and the broker token wherever
    the lease token was presented."""
    out: list[tuple[str, str]] = []
    for name, value in headers:
        lname = name.lower()
        if lname in _HOP_BY_HOP:
            continue
        if lname == "authorization":
            out.append((name, f"Bearer {broker_token}"))
        elif lname == "x-api-key":
            out.append((name, broker_token))
        else:
            out.append((name, value))
    return out


def _base_for(routes: Mapping[str, str], route: str) -> str | None:
    """The real base URL ``route`` is forwarded to under a lease on ``routes``: its own, or for a
    ``free.<host>`` (a plain lowercase DNS name) under a lease on ``free.*``, the wildcard's base
    with that name in its place (OpenAgenticFramework#55). ``free.*`` itself names no site and is
    reached by nobody; ``None`` for anything else."""
    if route == _WILDCARD:
        return None
    base = routes.get(route)
    if base is not None:
        return base
    wildcard = routes.get(_WILDCARD)
    host = route[len(_FREE) :] if route.startswith(_FREE) else ""
    if wildcard is None or _HOST.fullmatch(host) is None or host.rsplit(".", 1)[-1][:1].isdigit():
        return None
    return wildcard[: -len(_WILDCARD)] + route


def _split_target(target: str) -> tuple[str, str]:
    """``(route, rest)`` of ``/c/<route><rest>``, where ``rest`` is the path after the route and
    the query, as sent. A target in absolute form, with a fragment, a backslash or a dot segment
    after up to three rounds of percent-decoding, is refused."""
    if not target.startswith(ROUTE_PREFIX) or "#" in target:
        raise _Refusal(400, "broker.path_refused")
    route, slash, rest = target[len(ROUTE_PREFIX) :].partition("/")
    route, _, query = route.partition("?") if not slash else (route, "", "")
    if not route:
        raise _Refusal(400, "broker.path_refused")
    path, _, _ = (slash + rest).partition("?")
    current = path
    for _ in range(_DECODE_ROUNDS + 1):
        if "\\" in current or any(s in (".", "..") for s in current.split("/")):
            raise _Refusal(400, "broker.path_refused")
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    else:
        raise _Refusal(400, "broker.path_refused")  # encoded deeper than we read
    return route, (slash + rest) if slash else (f"?{query}" if query else "")


def _fixed(handler: BaseHTTPRequestHandler, size: int) -> Iterator[bytes]:
    left = size
    while left > 0:
        chunk = handler.rfile.read(min(_CHUNK, left))
        if not chunk:
            raise ConnectionResetError("the request body ended early")
        left -= len(chunk)
        yield chunk


def _dechunked(handler: BaseHTTPRequestHandler) -> bytes:
    """A chunked body, read whole: each size line strictly hex (an extension after ``;`` allowed),
    each chunk followed by CRLF, at most ``MAX_CHUNKED_BYTES`` in all; anything else is refused."""
    form = _Refusal(400, "broker.request_form_refused")
    out = bytearray()
    while True:
        line = handler.rfile.readline(1026)
        if not line.endswith(b"\r\n"):
            raise form
        digits = line[:-2].split(b";", 1)[0].strip()
        if not _HEX.fullmatch(digits):
            raise form
        size = int(digits, 16)
        if size == 0:
            for _ in range(64):
                trailer = handler.rfile.readline(1026)
                if trailer == b"\r\n":
                    return bytes(out)
                if not trailer.endswith(b"\r\n"):
                    raise form
            raise form
        if len(out) + size > MAX_CHUNKED_BYTES:
            raise _Refusal(413, "broker.request_form_refused")
        for chunk in _fixed(handler, size):
            out += chunk
        if handler.rfile.read(2) != b"\r\n":
            raise form
