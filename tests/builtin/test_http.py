# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``http.get`` and ``http.request``: allowed hosts through credential-free routes, or a path
under the agent's HTTP connection; any status is a result; no credential from the tool."""

import json

import pytest

from oaf_box.builtin.http import KEPT_HEADERS
from oaf_box.library import route_env_name
from tests.builtin.broker import Answer
from tests.builtin.conftest import BROKER_TOKEN, Box, MakeBox
from tests.builtin.upstream import GITHUB, GMAIL, HTTP, SITE


async def test_get_a_url_goes_through_the_hosts_credential_free_route(box: Box) -> None:
    result = await box.call("http.get", {"url": "https://example.com/status"})
    assert result.output is not None, result.error
    assert result.output["status"] == 200 and result.output["body"] == '{"ok": true}'
    assert result.output["headers"]["etag"] == '"v1"' and result.untrusted
    seen = box.broker.seen[-1]
    assert (seen.route, seen.method, seen.path) == (SITE, "GET", "/status")
    # The broker token is the only credential the tool sends; it never comes back.
    assert seen.headers["authorization"] == f"Bearer {BROKER_TOKEN}"
    assert BROKER_TOKEN not in result.model_dump_json()


async def test_get_a_path_goes_through_the_http_connection(box: Box) -> None:
    result = await box.call("http.get", {"path": "/v1/items"})
    assert result.output is not None and result.output["status"] == 200
    assert box.broker.seen[-1].route == HTTP


async def test_a_host_the_agent_does_not_allow_has_no_route(box: Box) -> None:
    result = await box.call("http.get", {"url": "https://elsewhere.example.net/"})
    assert result.error is not None and result.error.code == "tool.host_not_allowed"
    assert not box.broker.seen


async def test_url_and_path_together_or_neither_are_refused(box: Box) -> None:
    both = await box.call("http.get", {"url": "https://example.com/", "path": "/"})
    neither = await box.call("http.get", {})
    for result in (both, neither):
        assert result.error is not None and result.error.code == "tool.input_invalid"


async def test_a_credential_header_or_a_url_with_a_user_or_port_is_refused(box: Box) -> None:
    for given in (
        {"url": "https://example.com/status", "headers": {"Authorization": "Bearer x"}},
        {"url": "https://example.com/status", "headers": {"cookie": "a=b"}},
        {"url": "https://user:pw@example.com/status"},
        {"url": "https://example.com:8443/status"},
    ):
        result = await box.call("http.get", given)
        assert result.error is not None and result.error.code == "tool.input_invalid", given
    assert not box.broker.seen


async def test_request_sends_its_body_and_any_status_is_a_result(box: Box) -> None:
    result = await box.call(
        "http.request",
        {"url": "https://example.com/hooks/build", "method": "POST", "body": "go"},
    )
    assert result.output is not None and result.output["status"] == 202
    assert box.broker.seen[-1].body == b"go"
    missing = await box.call("http.get", {"url": "https://example.com/nothing-here"})
    # The fake broker answers an unlisted path as a broker refusal, which is a failure.
    assert missing.error is not None and missing.error.code == "broker.path_refused"


async def test_http_request_never_follows_a_redirect(box: Box) -> None:
    """M05 A2: ``http.request`` follows none, even to the same allowed host; the status comes
    back and the ``Location`` does not."""
    box.broker.route(
        SITE,
        [
            Answer(
                "POST",
                "/moved",
                status=307,
                body="",
                headers={"Location": "https://example.com/status?token=planted"},
            )
        ],
    )
    result = await box.call("http.request", {"url": "https://example.com/moved", "method": "POST"})
    assert result.output is not None and result.output["status"] == 307
    # A Location can carry a token in its query: it is not among the headers returned.
    assert "location" not in result.output["headers"]
    assert "planted" not in result.model_dump_json()
    assert [(s.method, s.path) for s in box.broker.seen] == [("POST", "/moved")]


async def test_http_get_on_a_connection_path_follows_no_redirect(box: Box) -> None:
    """On a connection path a redirect is returned: nothing the connection's upstream answers
    moves the call onto another route, even to an allowed host."""
    box.broker.route(
        HTTP,
        [
            Answer(
                "GET",
                "/v1/moved",
                status=302,
                body="",
                headers={"Location": "https://example.com/"},
            )
        ],
    )
    result = await box.call("http.get", {"path": "/v1/moved"})
    assert result.output is not None and result.output["status"] == 302
    assert [s.route for s in box.broker.seen] == [HTTP]


async def test_only_content_headers_come_back(box: Box) -> None:
    """The box cannot see the secret the broker injected, so it cannot scrub one reflected in a
    header: only the allow-list returns, never a cookie, an auth challenge or an echo."""
    reflected = {
        "Set-Cookie": "session=planted-secret",
        "WWW-Authenticate": "Bearer realm=planted-secret",
        "X-Echo-Authorization": "Bearer planted-secret",
        "Location": "https://x.example/?token=planted-secret",
        "Date": "Wed, 18 Nov 2026 09:00:00 GMT",
    }
    box.broker.route(SITE, [Answer("GET", "/echo", body={"ok": 1}, headers=reflected)])
    result = await box.call("http.get", {"url": "https://example.com/echo"})
    assert result.output is not None
    assert set(result.output["headers"]) <= set(KEPT_HEADERS)
    assert result.output["headers"]["date"] == reflected["Date"]
    assert "planted-secret" not in json.dumps(result.output["headers"])


async def test_http_tools_get_only_http_connection_and_credential_free_routes(
    make_box: MakeBox,
) -> None:
    """A Gmail or GitHub connection bound to ``http.get`` never reaches it: only routes named
    ``free.<host>`` and ``<connection_id>.http``."""
    bound = {"http.get": [GMAIL, GITHUB, HTTP, SITE], "http.request": [GMAIL, SITE]}
    box = await make_box(bound, ())
    env = box.runner._route_env(box.runner._tools[("http.get", 1)])
    assert set(env) == {route_env_name(HTTP), route_env_name(SITE)}
    # With only a Gmail connection and an allowed host, a path has no connection to go to.
    request = await box.call(
        "http.request", {"path": "/gmail/v1/users/me/messages/send", "method": "POST"}
    )
    assert request.error is not None and request.error.code == "broker.destination_not_bound"
    assert not box.broker.seen


@pytest.mark.parametrize(
    ("path", "code", "reached"),
    [
        ("https://elsewhere.example.net/hook", "tool.input_invalid", None),
        ("/https://elsewhere.example.net/hook", "tool.input_invalid", None),
        ("@elsewhere.example.net/hook", "tool.input_invalid", None),
        ("\\\\elsewhere.example.net\\hook", "tool.input_invalid", None),
        ("/../../c/other.http/hook", "broker.path_refused", None),
        ("/%2e%2e/%2e%2e/c/other.http/hook", "broker.path_refused", None),
        ("/hook\r\nHost: elsewhere.example.net", "broker.upstream_unreachable", None),
        # These two reach the broker, as a path of the connection's own site that it does not allow.
        ("//elsewhere.example.net/hook", "broker.path_refused", "//elsewhere.example.net/hook"),
        ("/hook?to=//elsewhere.example.net", "broker.path_refused", "/hook"),
    ],
)
async def test_no_path_leaves_the_connection_it_is_sent_under(
    box: Box, path: str, code: str, reached: str | None
) -> None:
    """What an ``output.webhook`` step sends (oaf-api#17): its path may come from a trigger's
    content. It is refused in the box, or it reaches the connection's own route, whose site the
    broker takes from the connection."""
    result = await box.call("http.request", {"method": "POST", "path": path, "json": {"n": 1}})
    assert result.error is not None and result.error.code == code
    assert [(s.route, s.path) for s in box.broker.seen] == ([(HTTP, reached)] if reached else [])
