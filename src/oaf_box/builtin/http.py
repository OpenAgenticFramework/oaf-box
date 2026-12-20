# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``http.get`` (read) and ``http.request`` (write_act, never retried after an unknown outcome).

A request goes either to a **URL** on one of the agent's allowed hosts, through that host's
credential-free route, or to a **path** under the agent's bound HTTP connection (kinds
``http_api_key``, ``http_bearer``, ``http_basic``), whose route carries the base URL and injects
the key. Exactly one of the two. Any status the service answers is a result, not a failure; only
a broker refusal or no answer at all fails. Only content-describing response headers come back
(``KEPT_HEADERS``); a redirect's ``location`` does not. A credential header in the input is
refused: the broker sets the credential, never the tool.

``http.get`` on a URL follows a redirect to another allowed host, at most five (M05 A2); on a
connection path it follows none, so nothing the connection's upstream answers moves the call off
that route. ``http.request`` never follows one: the status comes back and the ``location`` does
not. ``http.request`` schema version 2 takes ``json`` (any JSON value) in place of ``body``, sent
with ``content-type: application/json`` unless the input sets a content type.
"""

import json
from typing import Any

from ._route import (
    Asking,
    Failure,
    connection_route,
    free_route,
    get_following,
    has_own_route,
    send,
    split_url,
    text,
)

#: The most of a response body returned.
MAX_BODY_BYTES = 1024 * 1024
#: The connection route's template for the three HTTP kinds (worker ruling).
TEMPLATE = "http"
_REFUSED_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization", "host"})
#: The only response headers returned. The box never sees the secret the broker injected, so it
#: cannot scrub one an upstream reflects back: only headers that describe the content are
#: returned, never one that can carry a credential, a cookie or a URL (``location``, whose query
#: can hold a token). The body is the broker's to redact (oaf-runner#63).
KEPT_HEADERS = (
    "cache-control",
    "content-language",
    "content-length",
    "content-type",
    "date",
    "etag",
    "expires",
    "last-modified",
)


def _target(given: dict[str, Any]) -> tuple[str, str, str | None]:
    """``(base, path_and_query, host)``: ``host`` is the site a URL names, ``None`` on a
    connection path."""
    url, path = given.get("url"), given.get("path")
    if (url is None) == (path is None):
        raise Failure("tool.input_invalid", "give exactly one of url and path")
    if url is not None:
        host, rest = split_url(str(url))
        base, host = free_route(host)
        if not has_own_route(host):
            # Only ``http.request`` comes here with a URL. The broker sends nothing but ``GET`` on
            # a credential-free route, so nobody is asked about a site for a write that could
            # never go: refused in the box, as without the wildcard (OpenAgenticFramework#55).
            raise Failure(
                "tool.host_not_allowed", f"{host} is not one of this agent's allowed hosts"
            )
        return base, rest, host
    if not str(path).startswith("/") or "://" in str(path):
        raise Failure("tool.input_invalid", "the path is relative to the connection, from /")
    return connection_route(TEMPLATE), str(path), None


def _headers(given: dict[str, Any]) -> dict[str, str]:
    headers = {str(k): str(v) for k, v in (given.get("headers") or {}).items()}
    if any(k.lower() in _REFUSED_HEADERS for k in headers):
        raise Failure("tool.input_invalid", "a credential or host header is set by the broker")
    return headers


def _payload(given: dict[str, Any], headers: dict[str, str]) -> bytes | None:
    """The body to send: ``body`` as text, or ``json`` serialised (setting its content type), at
    most ``MAX_BODY_BYTES``; both at once is ``tool.input_invalid``."""
    if "json" in given:
        if "body" in given:
            raise Failure("tool.input_invalid", "give body or json, not both")
        data = json.dumps(given["json"], ensure_ascii=False, separators=(",", ":")).encode()
        if len(data) > MAX_BODY_BYTES:
            raise Failure("tool.input_invalid", "the JSON body is larger than 1 MiB")
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
        return data
    body = given.get("body")
    return None if body is None else str(body).encode("utf-8")


def _call(given: dict[str, Any], method: str) -> dict[str, Any]:
    headers = _headers(given)
    if method == "GET" and given.get("url") is not None and given.get("path") is None:
        answer = get_following(str(given["url"]), headers=headers, max_bytes=MAX_BODY_BYTES)
    else:
        base, rest, host = _target(given)
        data = _payload(given, headers)
        if host is None:
            answer = send(base, method, rest, headers=headers, body=data, max_bytes=MAX_BODY_BYTES)
        else:
            # A site: sent again, body and all, while the person is asked about it. The broker
            # sent nothing upstream for a "pending", so this repeats no effect.
            answer, _ = Asking().send(
                base, host, method, rest, headers=headers, body=data, max_bytes=MAX_BODY_BYTES
            )
    broker = answer.broker_code()
    if broker is not None:
        raise Failure(broker, f"the broker refused the request (HTTP {answer.status})")
    return {
        "status": answer.status,
        "headers": {k: answer.headers[k] for k in KEPT_HEADERS if k in answer.headers},
        "body": text(answer.body),
        "truncated": answer.truncated,
    }


def get(given: dict[str, Any]) -> dict[str, Any]:
    return _call(given, "GET")


def request(given: dict[str, Any]) -> dict[str, Any]:
    return _call(given, str(given["method"]))
