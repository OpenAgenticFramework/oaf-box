# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A fake broker for the built-in tools' tests: ``/c/<route>/<path>`` served from recorded answers.

It checks what the real broker checks first (M10): the broker token, then that the route is bound,
then that the method and path are on its recorded list (``broker.token_invalid``,
``broker.destination_not_bound``, ``broker.path_refused``, each as the broker's JSON error). Every
request it sees is kept, so a test can assert what the tool sent, and what it never sent.
"""

import json
import threading
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass(frozen=True)
class Answer:
    """One recorded upstream answer to ``method path`` (``query``: the query that must match,
    as a mapping; ``None`` matches any). ``body`` is JSON unless it is ``str`` or ``bytes``."""

    method: str
    path: str
    status: int = 200
    body: Any = None
    headers: Mapping[str, str] = field(default_factory=dict)
    query: Mapping[str, str] | None = None

    def matches(self, method: str, path: str, query: str) -> bool:
        if method != self.method or path != self.path:
            return False
        return self.query is None or dict(urllib.parse.parse_qsl(query)) == dict(self.query)

    def encoded(self) -> tuple[bytes, str]:
        if isinstance(self.body, bytes):
            return self.body, "application/octet-stream"
        if isinstance(self.body, str):
            return self.body.encode(), "text/plain; charset=utf-8"
        return json.dumps(self.body).encode(), "application/json"


@dataclass(frozen=True)
class Seen:
    method: str
    route: str
    path: str
    query: str
    headers: Mapping[str, str]
    body: bytes


class FakeBroker:
    def __init__(self, token: str) -> None:
        self.token = token
        self.routes: dict[str, list[Answer]] = {}
        self.seen: list[Seen] = []
        self.url = ""
        #: Mail routes by name: ``(template, handler)``; the handler answers the four requests.
        self.mail: dict[str, tuple[str, Any]] = {}
        #: OpenAgenticFramework#55: how many more requests on a route the broker answers
        #: ``409 broker.host_access_pending`` (the person has not answered yet), and the routes
        #: whose site the person denied (``403 broker.host_denied``).
        self.pending: dict[str, int] = {}
        self.denied: set[str] = set()

    def route(self, name: str, answers: Iterable[Answer]) -> None:
        self.routes.setdefault(name, []).extend(answers)

    def base(self, name: str) -> str:
        return f"{self.url}/c/{name}"

    def _answer(
        self, method: str, raw_path: str, headers: Mapping[str, str], body: bytes
    ) -> tuple[int, bytes, dict[str, str]]:
        parts = urllib.parse.urlsplit(raw_path)
        if not parts.path.startswith("/c/"):
            return _broker(400, "broker.request_form_refused")
        route, _, rest = parts.path[3:].partition("/")
        self.seen.append(Seen(method, route, "/" + rest, parts.query, dict(headers), body))
        if headers.get("authorization") != f"Bearer {self.token}":
            return _broker(401, "broker.token_invalid")
        if self.pending.get(route, 0) > 0:
            self.pending[route] -= 1
            return _broker(409, "broker.host_access_pending")
        if route in self.denied:
            return _broker(403, "broker.host_denied")
        if route in self.mail:
            template, handler = self.mail[route]
            return handler.answer(template, method, "/" + rest, parts.query, body)  # type: ignore[no-any-return]
        answers = self.routes.get(route)
        if answers is None:
            return _broker(403, "broker.destination_not_bound")
        for answer in answers:
            if answer.matches(method, "/" + rest, parts.query):
                data, kind = answer.encoded()
                return answer.status, data, {"Content-Type": kind, **answer.headers}
        return _broker(403, "broker.path_refused")


def _broker(status: int, code: str) -> tuple[int, bytes, dict[str, str]]:
    body = json.dumps({"error": {"code": code, "message": "refused"}}).encode()
    return status, body, {"Content-Type": "application/json"}


@contextmanager
def serving(broker: FakeBroker) -> Iterator[FakeBroker]:
    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {k.lower(): v for k, v in self.headers.items()}
            status, data, sent = broker._answer(self.command, self.path, headers, body)
            self.send_response(status)
            for name, value in sent.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    broker.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield broker
    finally:
        server.shutdown()
        server.server_close()
