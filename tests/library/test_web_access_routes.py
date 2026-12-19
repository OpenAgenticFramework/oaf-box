# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""OpenAgenticFramework#55: the route ``free.*`` a box gets under ``ask`` and ``any_public``, and
the longer call a tool holding it may take while a person is asked."""

import pytest
from oaf_kernel.contracts.m09_orchestrator import HOST_ACCESS_DEADLINE_S
from oaf_kernel.contracts.m10_runner import FREE_WILDCARD_ROUTE

from oaf_box.builtin import _route
from oaf_box.library import (
    HOST_WAIT_S,
    WEB_ACCESS_ENV,
    BoxToolRunner,
    route_env_name,
    web_access_routes,
)
from oaf_box.library.routes import tool_route_env
from oaf_box.library.runner import CALL_TIMEOUT_S


@pytest.mark.parametrize("mode", ["ask", "any_public"])
def test_ask_and_any_public_get_the_wildcard_route(mode: str) -> None:
    assert web_access_routes(mode, "http://broker:8080/") == {
        "free.*": "http://broker:8080/c/free.*"
    }


@pytest.mark.parametrize("mode", [None, "", "listed_only", "none", "ASK", "any"])
def test_listed_only_none_and_unknown_get_nothing(mode: str | None) -> None:
    assert web_access_routes(mode, "http://broker:8080") == {}


def test_the_names_match_the_kernel_and_the_runner() -> None:
    assert FREE_WILDCARD_ROUTE == "free.*" == _route.WILDCARD_ROUTE
    assert WEB_ACCESS_ENV == "OAF_WEB_ACCESS"


def test_the_wildcard_has_its_own_setting_name() -> None:
    assert route_env_name("free.*") == "OAF_ROUTE_FREE__"
    # A host has at least one dot and labels of one character or more, so no host's route maps
    # to the wildcard's setting.
    for host in ("a.b", "x-y.example", "a.b-c.d"):
        assert route_env_name("free." + host) != "OAF_ROUTE_FREE__"


def test_the_box_waits_as_long_as_the_tools_do() -> None:
    assert HOST_WAIT_S == _route.HOST_WAIT_S
    assert HOST_WAIT_S > HOST_ACCESS_DEADLINE_S


def _runner(bound: list[str]) -> BoxToolRunner:
    routes = {
        "free.example.com": "http://broker:8080/c/free.example.com",
        "free.*": "http://broker:8080/c/free.*",
    }
    return BoxToolRunner(routes=routes, tool_routes={"web.fetch": bound}, timeout_s=CALL_TIMEOUT_S)


def test_a_tool_holding_the_wildcard_gets_the_longer_timeout() -> None:
    runner = _runner(["free.example.com", "free.*"])
    assert runner._call_timeout(_route_names(runner)) == CALL_TIMEOUT_S + HOST_WAIT_S


def test_a_tool_without_the_wildcard_keeps_its_timeout() -> None:
    runner = _runner(["free.example.com"])
    assert runner._call_timeout(_route_names(runner)) == CALL_TIMEOUT_S


def _route_names(runner: BoxToolRunner) -> dict[str, str]:
    return tool_route_env(runner._tool_routes["web.fetch"], runner._routes)
