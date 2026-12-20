# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""What every built-in tool shares: its routes, one request through the broker, and its failures.

**Standard library only**: this module runs in the package's own venv, where nothing else is
installed.

A tool reaches the outside only through the routes the library gave it, as ``OAF_ROUTE_<NAME>``
base URLs, sending ``OAF_BROKER_TOKEN`` as its only credential; the broker swaps it for the
connection's secret on the way out, so no secret is ever in the box. Two kinds of route reach a
built-in tool:

* a **connection route**, ``<connection_id>.<template>``, for a tool with a connection kind:
  ``connection_route(template)`` takes the one it was given, or among several the one named for
  ``template``;
* a **credential-free route** for one of the agent's allowed hosts, named ``free.<host>``
  (``free_route(host)``), for ``web.fetch``, ``rss.read`` and the ``http.*`` tools.

A route is always chosen by its **full name**, read from its base URL (``.../c/<route>``), never
from the environment variable's name: that encoding maps ``free.a-b.example.com`` and
``free.a.b-example.com`` to one name, so it can only find candidates, never decide between them.

``send`` follows no redirect (a redirect is an answer, returned as such) and no proxy setting is
read. ``get_following`` is the one place a redirect is followed, for ``web.fetch`` and ``http.get``
on a URL (M05 A2): at most ``MAX_REDIRECTS``, each hop a new ``GET`` on the next host's own
credential-free route, so the broker checks every hop's address as it checked the first; a hop that
is not on the list is ``tool.redirect_refused`` and never contacted. One call has ``TIMEOUT_S`` in
all, every hop included.
Every failure a tool means is a ``Failure`` naming a catalogued code; the message is fixed text
plus an HTTP status, never anything the upstream wrote.

**Sites the run has not listed** (OpenAgenticFramework#55). Under the workspace's ``ask`` and
``any_public`` modes the box is given one more route, ``free.*`` (``WILDCARD_ROUTE``). A host with
no ``free.<host>`` route of its own is then sent on the wildcard's base with the host written in
its place, ``.../c/free.<host>``, and the **broker** decides: under ``any_public`` it sends any
public host, under ``ask`` it asks the person. While the person has not answered the broker says
``409 broker.host_access_pending``; ``Asking`` sends the same request again every ``RESEND_S``
seconds until anything else comes back, each try with its own ``TIMEOUT_S``, and the whole wait of
one call bounded by ``HOST_WAIT_S``. ``403 broker.host_denied``, or no answer in time, is
``tool.host_denied``. Only on this path is a host normalised (lowercase, no trailing dot, IDNA
ASCII), as the broker asks M09 only with a host in that form. Without the wildcard
(``listed_only`` and ``none``) nothing here differs from before.
"""

import dataclasses
import hashlib
import http.client
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

ROUTE_ENV_PREFIX = "OAF_ROUTE_"
BROKER_TOKEN_ENV = "OAF_BROKER_TOKEN"
#: A credential-free route is named ``free.<host>`` (worker ruling; ``oaf_box.library.routes``).
FREE_ROUTE_PREFIX = "free."
#: One call may take this long, every redirect included (M05 A1).
TIMEOUT_S = 60.0
#: The redirects ``get_following`` follows in one call; a sixth is ``tool.redirect_refused``.
MAX_REDIRECTS = 5
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_READ_CHUNK = 64 * 1024
#: The most of a response body a tool reads.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
#: The route a host without its own route is sent through, under ``ask`` and ``any_public``.
WILDCARD_ROUTE = "free.*"
#: How long to wait before sending a request again that the broker answered "pending".
RESEND_S = 2.0
#: The longest one call waits for a person's answer: the card's own deadline (ten minutes, M09)
#: and a minute for M09 and the broker to act on it. ``oaf_box.library.routes`` holds the same.
HOST_WAIT_S = 660.0
#: Once a call is waiting, how many ``broker.upstream_unreachable`` in a row are sent again: the
#: broker answers that when its ask to M09 failed, and one lost ask must not end the wait.
LOST_ASKS = 3
HOST_PENDING = "broker.host_access_pending"
HOST_DENIED = "broker.host_denied"
_UNREACHABLE = "broker.upstream_unreachable"

_OUTSIDE = re.compile(r"[^A-Z0-9]")
_BROKER_CODE = re.compile(r"^broker\.[a-z_]{1,64}$")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})+$")


class Failure(Exception):
    """A failure the tool means: ``oaf_error_code`` is a catalogued code, ``str(exc)`` the
    message the agent sees."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message)
        self.oaf_error_code = code


def env_name(route: str) -> str:
    """``OAF_ROUTE_<NAME>`` for a route name: the library's ``route_env_name``."""
    return ROUTE_ENV_PREFIX + _OUTSIDE.sub("_", route.upper())


def _given() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.startswith(ROUTE_ENV_PREFIX) and v}


def route_name(base: str) -> str:
    """The full route name a base URL names: what follows its last ``/c/``; empty if none."""
    path = urllib.parse.urlsplit(base).path.rstrip("/")
    head, sep, name = path.rpartition("/c/")
    return urllib.parse.unquote(name) if sep and "/" not in name else ""


def address_literal(host: str) -> bool:
    """Whether ``host`` is an address rather than a name: an IPv6 literal, or a name whose last
    label starts with a digit (``10.0.0.5``, ``127.1``, ``0x7f.0.0.1``), which no top-level domain
    does."""
    return ":" in host or host.rsplit(".", 1)[-1][:1].isdigit()


def _listed(host: str) -> str | None:
    """The base URL of ``host``'s own ``free.<host>`` route, when the run has it."""
    base = _given().get(env_name(FREE_ROUTE_PREFIX + host))
    if base is None or route_name(base) != FREE_ROUTE_PREFIX + host:
        return None
    return base


def _wildcard() -> str | None:
    """The base URL of the ``free.*`` route, when the box was given it."""
    base = _given().get(env_name(WILDCARD_ROUTE))
    if base is None or route_name(base) != WILDCARD_ROUTE:
        return None
    return base


def has_own_route(host: str) -> bool:
    """Whether the run has ``host``'s own ``free.<host>`` route (a listed host)."""
    return _listed(host) is not None


def normal_host(host: str) -> str:
    """``host`` as the broker asks about it: one trailing dot dropped, an international name in
    its ASCII (IDNA) form, lowercase; ``tool.input_invalid`` when that is not a plain DNS name, or
    when the IDNA mapping would turn a label into another name (``straße`` into ``strasse``), so
    the site asked about is always the one the URL names."""
    invalid = Failure("tool.input_invalid", "the URL's host is not a plain DNS name")
    given = (host[:-1] if host.endswith(".") else host).lower()
    try:
        name = given.encode("idna").decode("ascii").lower()
        back = name.encode("ascii").decode("idna")
    except UnicodeError:
        raise invalid from None
    labels = given.split(".")
    if len(labels) != len(back.split(".")) or any(
        not mine.isascii() and mine != theirs
        for mine, theirs in zip(labels, back.split("."), strict=True)
    ):
        raise invalid
    if _HOST.fullmatch(name) is None or address_literal(name):
        raise invalid
    return name


def free_route(host: str) -> tuple[str, str]:
    """``(base, host)``: the base URL of the credential-free route for ``host`` and the host it
    reaches. Without the wildcard route, ``host``'s own ``free.<host>`` route, or
    ``tool.host_not_allowed`` naming the host when the agent does not allow it. With it, a host
    with no route of its own is normalised (``normal_host``) and sent on the wildcard's base as
    ``free.<host>``, for the broker to decide."""
    wildcard = _wildcard()
    if wildcard is None:
        if _HOST.fullmatch(host) is None:
            raise Failure("tool.input_invalid", "the URL's host is not a plain DNS name")
        base = _listed(host)
        if base is None:
            raise Failure(
                "tool.host_not_allowed", f"{host} is not one of this agent's allowed hosts"
            )
        return base, host
    base = _listed(host) if _HOST.fullmatch(host) else None
    if base is not None:
        return base, host
    host = normal_host(host)
    base = _listed(host)
    if base is not None:
        return base, host
    return wildcard[: -len(WILDCARD_ROUTE)] + FREE_ROUTE_PREFIX + host, host


def connection_route(template: str) -> str:
    """The base URL of this tool's connection route: the only one given, or among several the one
    whose name ends in ``.<template>``. ``broker.destination_not_bound`` when there is none, or
    when several are given and none (or more than one) is named for ``template``."""
    given = [v for v in _given().values() if not route_name(v).startswith(FREE_ROUTE_PREFIX)]
    if len(given) == 1 and route_name(given[0]):
        return given[0]
    named = [v for v in given if route_name(v).endswith("." + template)]
    if len(named) != 1:
        raise Failure("broker.destination_not_bound", "this tool has no connection bound for it")
    return named[0]


def split_url(url: str) -> tuple[str, str]:
    """``(host, path_and_query)`` of an ``https`` or ``http`` URL with no user, password, port or
    fragment; ``tool.input_invalid`` otherwise (the broker's route fixes scheme and port). An
    address in place of a host name is ``tool.address_literal``, before anything is sent."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise Failure("tool.input_invalid", "the URL is not an absolute http(s) URL") from None
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise Failure("tool.input_invalid", "the URL is not an absolute http(s) URL")
    if address_literal(parts.hostname):
        raise Failure("tool.address_literal", "the URL names an IP address, not a host name")
    if parts.username is not None or parts.password is not None or port is not None:
        raise Failure("tool.input_invalid", "the URL carries a user, a password or a port")
    if parts.fragment:
        raise Failure("tool.input_invalid", "the URL carries a fragment")
    path = parts.path or "/"
    return parts.hostname.lower(), path + (f"?{parts.query}" if parts.query else "")


@dataclass
class Response:
    """One answer: status, headers (lower-cased names), body, whether the body was cut at
    ``max_bytes``, and the URL that answered (set by ``get_following``, else empty)."""

    status: int
    headers: dict[str, str]
    body: bytes
    truncated: bool = False
    url: str = ""

    def json(self) -> object:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise Failure("tool.output_invalid", "the service did not answer JSON") from None

    def broker_code(self) -> str | None:
        """The broker's refusal code, when this answer is one: ``{"error": {"code":
        "broker.…"}}``; only that fixed vocabulary is ever read from a body."""
        if self.status < 400 or len(self.body) > 64 * 1024:
            return None
        try:
            data = json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        error = data.get("error") if isinstance(data, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if isinstance(code, str) and _BROKER_CODE.fullmatch(code):
            return code
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Every redirect comes back as the answer, its ``Location`` unread here (urllib's own
    handler parses it first, and a malformed one would fail the request)."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None

    def _answer(self, *args: object, **kwargs: object) -> None:
        return None

    http_error_301 = http_error_302 = http_error_303 = _answer
    http_error_307 = http_error_308 = _answer


#: The sockets the current thread's request opened, so a watchdog can cut them at the deadline.
_SOCKETS = threading.local()


def _watch(sock: socket.socket | None) -> None:
    sink = getattr(_SOCKETS, "sink", None)
    if sink is not None and sock is not None:
        sink.append(sock)


class _WatchedHTTP(http.client.HTTPConnection):
    def connect(self) -> None:
        super().connect()
        _watch(self.sock)


class _WatchedHTTPS(http.client.HTTPSConnection):
    def connect(self) -> None:
        """``HTTPSConnection.connect`` with the TLS socket watched **before** its handshake, so a
        handshake that trickles in is cut at the deadline too (the plain socket is detached when it
        is wrapped, so watching it would cut nothing)."""
        http.client.HTTPConnection.connect(self)
        server_hostname = getattr(self, "_tunnel_host", None) or self.host
        self.sock = self._context.wrap_socket(  # type: ignore[attr-defined]
            self.sock, server_hostname=server_hostname, do_handshake_on_connect=False
        )
        _watch(self.sock)
        self.sock.do_handshake()


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_WatchedHTTP, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_WatchedHTTPS, req)


def _cut(sockets: list[socket.socket], fired: list[bool]) -> None:
    """The deadline passed: shut every socket of the request, so whatever read is waiting (the
    status line, a header, the body) ends at once instead of at its own socket timeout. A shut
    socket reads as the end of the stream, so ``fired`` records that this was the deadline."""
    fired.append(True)
    for sock in sockets:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect(), _HTTPHandler(), _HTTPSHandler()
)


def send(
    base: str,
    method: str,
    path_and_query: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
    deadline: float | None = None,
) -> Response:
    """One request to ``base + path_and_query`` with the broker token as its credential. Any
    answer, 4xx and 5xx included, is a ``Response``; a request that gets none, or not all of it
    before ``deadline`` (``time.monotonic()``; ``TIMEOUT_S`` from now by default), is
    ``broker.upstream_unreachable``."""
    if deadline is None:
        deadline = time.monotonic() + TIMEOUT_S
    if not path_and_query.startswith("/"):
        path_and_query = "/" + path_and_query
    token = os.environ.get(BROKER_TOKEN_ENV, "")
    sent = {k: v for k, v in (headers or {}).items()}
    sent["Authorization"] = f"Bearer {token}"
    sent.setdefault("User-Agent", "oaf-builtin")
    request = urllib.request.Request(
        base.rstrip("/") + path_and_query, data=body, headers=sent, method=method
    )
    unreachable = Failure("broker.upstream_unreachable", "the service could not be reached")
    left = deadline - time.monotonic()
    if left <= 0:
        raise unreachable
    sockets: list[socket.socket] = []
    fired: list[bool] = []
    watchdog = threading.Timer(left, _cut, (sockets, fired))
    watchdog.daemon = True
    _SOCKETS.sink = sockets
    watchdog.start()
    try:
        answer = _exchange(request, deadline, max_bytes, unreachable)
    finally:
        watchdog.cancel()
        _SOCKETS.sink = None
    if fired or time.monotonic() > deadline:
        raise unreachable  # cut short: what was read may be missing headers or body
    return answer


def _exchange(
    request: urllib.request.Request, deadline: float, max_bytes: int, unreachable: Failure
) -> "Response":
    left = deadline - time.monotonic()
    if left <= 0:
        raise unreachable
    try:
        handle = _OPENER.open(request, timeout=left)
    except urllib.error.HTTPError as answer:
        handle = answer
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        raise unreachable from None
    with handle:
        status = handle.status if hasattr(handle, "status") else handle.getcode()
        names = {k.lower(): v for k, v in handle.headers.items()}
        raw = bytearray()
        try:
            # What has arrived, a piece at a time, each wait bounded by the time left, so a body
            # that trickles in cannot hold the call past its deadline.
            while len(raw) <= max_bytes:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise unreachable
                # The response drops its socket once the body is read; until then, bound the wait.
                sock = getattr(getattr(getattr(handle, "fp", None), "raw", None), "_sock", None)
                if sock is not None and sock.fileno() != -1:
                    sock.settimeout(left)
                chunk = handle.read1(min(_READ_CHUNK, max_bytes + 1 - len(raw)))
                if not chunk:
                    break
                raw += chunk
        except (OSError, ValueError, http.client.HTTPException):
            raise unreachable from None
    return Response(int(status), names, bytes(raw[:max_bytes]), len(raw) > max_bytes)


class Asking:
    """One call's wait for a person's answer about a site (module docstring). The wait starts at
    the first "pending" and is shared by every request of the call, so a chain of redirects cannot
    wait longer than one call may."""

    def __init__(self) -> None:
        self._until: float | None = None

    def send(
        self,
        base: str,
        host: str,
        method: str,
        path_and_query: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        max_bytes: int = MAX_RESPONSE_BYTES,
        deadline: float | None = None,
    ) -> tuple[Response, float | None]:
        """``send`` on a credential-free route, sent again while the broker says the person has
        not answered; the answer and the deadline the last try had (a try after a wait gets
        ``TIMEOUT_S`` of its own). ``tool.host_denied`` when the person said no or did not
        answer in time. Only a request on the wildcard's base waits: on a host's own route the
        broker never asks, so a 409 or 403 there is the site's answer, returned as before."""
        if base == _listed(host):
            answer = send(
                base,
                method,
                path_and_query,
                headers=headers,
                body=body,
                max_bytes=max_bytes,
                deadline=deadline,
            )
            return answer, deadline
        lost = 0
        while True:
            answer = send(
                base,
                method,
                path_and_query,
                headers=headers,
                body=body,
                max_bytes=max_bytes,
                deadline=deadline,
            )
            code = answer.broker_code()
            if code == HOST_DENIED:
                raise Failure("tool.host_denied", f"{host} was not allowed for this run")
            if code == _UNREACHABLE and self._until is not None and lost < LOST_ASKS:
                lost += 1
            elif code != HOST_PENDING:
                return answer, deadline
            else:
                lost = 0
            now = time.monotonic()
            if self._until is None:
                self._until = now + HOST_WAIT_S
            if now + RESEND_S > self._until:
                raise Failure("tool.host_denied", f"no answer about {host} came in time")
            time.sleep(RESEND_S)
            deadline = time.monotonic() + TIMEOUT_S


def get_following(
    url: str, *, headers: dict[str, str] | None = None, max_bytes: int = MAX_RESPONSE_BYTES
) -> Response:
    """``GET url`` on its host's credential-free route, following a redirect to another allowed
    host (M05 A2). The ``Location`` is resolved against the URL of the hop that returned it and
    must pass ``split_url`` and ``free_route`` exactly as a URL in the input does; otherwise, or on
    a sixth redirect, ``tool.redirect_refused``, and that hop is never contacted. Every hop is a
    ``GET`` with no body; the input's headers go only to the first host. The whole call shares one
    ``TIMEOUT_S`` deadline, which starts again after a wait for a person's answer (``Asking``,
    which the call's hops share). With the wildcard route a hop to a host the run has not listed
    goes to the broker like a first request. A redirect with no ``Location`` is returned as the
    answer. The answer's ``url`` is the URL of the hop that gave it."""
    deadline: float | None = time.monotonic() + TIMEOUT_S
    first, rest = split_url(url)
    base, first = free_route(first)
    current, host, asking = url, first, Asking()
    sent = dict(headers or {})
    for hop in range(MAX_REDIRECTS + 1):
        answer, deadline = asking.send(
            base, host, "GET", rest, headers=sent, max_bytes=max_bytes, deadline=deadline
        )
        location = answer.headers.get("location")
        if answer.status not in REDIRECT_STATUSES or not location:
            return dataclasses.replace(answer, url=current)
        if hop == MAX_REDIRECTS:
            raise Failure("tool.redirect_refused", f"more than {MAX_REDIRECTS} redirects")
        try:
            target = urllib.parse.urljoin(current, location.strip())
            host, rest = split_url(target)
            base, host = free_route(host)
        except (Failure, ValueError):
            raise Failure(
                "tool.redirect_refused",
                "the site redirected to an address this agent may not reach",
            ) from None
        if host != first:
            sent = {}
        current = target
    raise AssertionError("unreachable")  # the loop returns or raises


def refused(response: Response, fallback: str, what: str) -> Failure:
    """The failure for an answer that is not the one expected: the broker's own code when the
    broker refused, else ``fallback``, with fixed text and the status."""
    broker = response.broker_code()
    if broker is not None:
        return Failure(broker, f"the broker refused the request (HTTP {response.status})")
    return Failure(fallback, f"{what} (HTTP {response.status})")


def text(raw: bytes) -> str:
    """``raw`` as text: UTF-8, with anything undecodable replaced."""
    return raw.decode("utf-8", "replace")


def service_failure(response: Response, what: str) -> Failure:
    """The failure for a Google API answer that is not the one expected: the broker's code when
    it refused; 401 and 403 ``connection.needs_attention`` (the connection's grant does not
    cover this); 429 ``broker.rate_limited``; 400, 404, 409 and 422 ``tool.input_invalid`` (the
    service refused what was asked, or found nothing by that id); anything else
    ``platform.unavailable``."""
    status = response.status
    if status in (401, 403):
        code = "connection.needs_attention"
    elif status == 429:
        code = "broker.rate_limited"
    elif status in (400, 404, 409, 422):
        code = "tool.input_invalid"
    else:
        code = "platform.unavailable"
    return refused(response, code, what)


def key_digest(key: str, size: int = 32) -> str:
    """The first ``size`` hex characters of the SHA-256 of an idempotency key: what a marker or a
    derived id carries, never the key itself."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:size]
