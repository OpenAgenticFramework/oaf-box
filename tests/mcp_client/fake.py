# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A fake broker in front of fake outside MCP servers, on loopback, for the MCP client's tests.

The broker checks what the real one checks first (M10): the broker token, then that the route is
bound (``broker.token_invalid``, ``broker.destination_not_bound``, as its JSON error). Behind each
route sits a ``FakeMcpServer`` speaking streamable HTTP: ``initialize``, the ``initialized``
notification, ``tools/list`` (its **live** listing, which a test may change after pinning) and
``tools/call``, answered by the test's ``answer`` function. Every request is kept, headers and
body, so a test can assert what was sent and what never was.
"""

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

#: A planted broker token: never a credential.
BROKER_TOKEN = "oaf-broker-planted-mcp-0123456789abcdef"
#: What a server answers a tools/call with: (status, content type, body bytes, extra headers).
Raw = tuple[int, str, bytes, dict[str, str]]


@dataclass(frozen=True)
class Seen:
    route: str
    path: str
    headers: dict[str, str]
    body: bytes

    @property
    def message(self) -> dict[str, Any]:
        loaded = json.loads(self.body)
        assert isinstance(loaded, dict)
        return loaded


def _result(structured: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(structured)}],
        "structuredContent": structured,
    }


@dataclass
class FakeMcpServer:
    """One outside MCP server. ``tools`` is its live ``tools/list``; ``answer(name, arguments)``
    is the ``result`` of a ``tools/call`` (a dict), or a ``Raw`` answer to send as is."""

    tools: list[dict[str, Any]] = field(default_factory=list)
    answer: Callable[[str, dict[str, Any]], dict[str, Any] | Raw] = lambda n, a: _result({})
    event_stream: bool = False
    session_id: str | None = None
    #: More headers on the initialize answer (a ``Set-Cookie``, say).
    init_headers: dict[str, str] = field(default_factory=dict)
    #: Messages sent in the same event stream before the response (server requests, notices).
    before: list[dict[str, Any]] = field(default_factory=list)
    #: Seconds to hold a tools/call (or initialize, with ``hold_initialize``) before answering.
    hold_s: float = 0.0
    hold_initialize: bool = False
    released: threading.Event = field(default_factory=threading.Event)

    def respond(self, message: dict[str, Any]) -> Raw:
        method = message.get("method")
        request_id = message.get("id")
        if method == "notifications/initialized":
            return 202, "application/json", b"", {}
        if method == "initialize":
            if self.hold_initialize:
                self.released.wait(self.hold_s)
            result: dict[str, Any] | Raw = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": self.tools}
        elif method == "tools/call":
            if self.hold_s and not self.hold_initialize:
                self.released.wait(self.hold_s)
            params = message["params"]
            result = self.answer(params["name"], params.get("arguments", {}))
        else:
            result = {}
        if isinstance(result, tuple):
            return result
        reply = {"jsonrpc": "2.0", "id": request_id, "result": result}
        headers = (
            {"Mcp-Session-Id": self.session_id}
            if self.session_id and method == "initialize"
            else {}
        )
        if method == "initialize":
            headers |= self.init_headers
        if self.event_stream:
            events = [*self.before, reply] if method == "tools/call" else [reply]
            text = "".join(f"event: message\ndata: {json.dumps(e)}\n\n" for e in events)
            return 200, "text/event-stream", text.encode(), headers
        return 200, "application/json", json.dumps(reply).encode(), headers


class FakeBroker:
    def __init__(self, token: str = BROKER_TOKEN) -> None:
        self.token = token
        self.servers: dict[str, FakeMcpServer] = {}
        self.seen: list[Seen] = []
        self.url = ""

    def base(self, route: str) -> str:
        return f"{self.url}/c/{route}"

    def on(self, route: str) -> list[Seen]:
        return [s for s in self.seen if s.route == route]

    def handle(self, path: str, headers: dict[str, str], body: bytes) -> Raw:
        if not path.startswith("/c/"):
            return _broker(400, "broker.request_form_refused")
        route, _, rest = path[3:].partition("/")
        self.seen.append(Seen(route, "/" + rest, headers, body))
        if headers.get("authorization") != f"Bearer {self.token}":
            return _broker(401, "broker.token_invalid")
        server = self.servers.get(route)
        if server is None:
            return _broker(403, "broker.destination_not_bound")
        return server.respond(json.loads(body))


def _broker(status: int, code: str) -> Raw:
    body = json.dumps({"error": {"code": code, "message": "refused"}}).encode()
    return status, "application/json", body, {}


@contextmanager
def serving(broker: FakeBroker) -> Iterator[FakeBroker]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {k.lower(): v for k, v in self.headers.items()}
            status, kind, data, extra = broker.handle(self.path, headers, body)
            try:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    broker.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield broker
    finally:
        for fake in broker.servers.values():
            fake.released.set()
        server.shutdown()
        server.server_close()
