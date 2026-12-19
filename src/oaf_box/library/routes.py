# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Route base URLs, as a tool sees them (ADR 0002 rule 11; M10 ``/c/<route>``).

A box reaches the outside only through broker routes. Each route a tool is bound to reaches the
tool as one environment variable, ``OAF_ROUTE_<NAME>=http://broker:<port>/c/<route>``, where
``<NAME>`` is the route name upper-cased with every character outside ``A-Z 0-9`` written ``_``
(``conn_1a2b.github_api`` is ``OAF_ROUTE_CONN_1A2B_GITHUB_API``). A tool is given **only its own
routes**, and ``OAF_BROKER_TOKEN`` only when it has at least one: never the run token, never another
tool's route, never the box's own environment.

Under the workspace's ``ask`` and ``any_public`` web access modes a run has one more route,
``free.*`` (``web_access_routes``; OpenAgenticFramework#55): the web tools send a host with no
``free.<host>`` route of their own through it, and the broker decides. The runner tells the box the
run's mode in ``OAF_WEB_ACCESS`` (``WEB_ACCESS_ENV``); whoever builds the run's routes adds these.
"""

import re
from collections.abc import Iterable, Mapping

from oaf_kernel.contracts.m07_engines import BoxRoute
from oaf_kernel.contracts.m10_runner import FREE_WILDCARD_ROUTE

__all__ = [
    "BROKER_TOKEN_ENV",
    "FREE_ROUTE_PREFIX",
    "FREE_WILDCARD_ROUTE",
    "HOST_WAIT_S",
    "ROUTE_ENV_PREFIX",
    "WEB_ACCESS_ENV",
    "credential_free_route",
    "route_env_name",
    "routes_from_spec",
    "web_access_routes",
]

ROUTE_ENV_PREFIX = "OAF_ROUTE_"
#: The broker token's setting, the same name the box agent reads it from (``BoxTokens``).
BROKER_TOKEN_ENV = "OAF_BROKER_TOKEN"
#: A credential-free route's name is this prefix and the host (worker ruling, oaf-box#3).
FREE_ROUTE_PREFIX = "free."
_OUTSIDE = re.compile(r"[^A-Z0-9]")
#: Where the runner writes the run's web access mode (M09 ``WebAccessMode``) in the box.
WEB_ACCESS_ENV = "OAF_WEB_ACCESS"
#: The modes under which a run has the ``free.*`` route.
_WILDCARD_MODES = frozenset({"ask", "any_public"})
#: The longest a web tool's call waits for a person's answer about a site: the card's deadline
#: (``HOST_ACCESS_DEADLINE_S``, ten minutes) and a minute for M09 and the broker to act on it. The
#: built-in tools hold the same value (``oaf_box.builtin._route.HOST_WAIT_S``; they import nothing).
HOST_WAIT_S = 660.0


def credential_free_route(host: str) -> str:
    """The route name of the credential-free route to ``host`` (a lowercase DNS name)."""
    if not host or host != host.lower():
        raise ValueError("a host is a lowercase DNS name")
    return FREE_ROUTE_PREFIX + host


def web_access_routes(mode: str | None, broker_url: str) -> dict[str, str]:
    """The routes a run's web access ``mode`` adds: ``free.*`` on ``<broker>/c/free.*`` under
    ``ask`` and ``any_public``, nothing under any other value (``listed_only``, ``none``, none at
    all, or one this box does not know, which fails closed)."""
    if mode not in _WILDCARD_MODES:
        return {}
    return {FREE_WILDCARD_ROUTE: f"{broker_url.rstrip('/')}/c/{FREE_WILDCARD_ROUTE}"}


def route_env_name(route: str) -> str:
    """``OAF_ROUTE_<NAME>`` for a route name."""
    if not route:
        raise ValueError("a route has a name")
    return ROUTE_ENV_PREFIX + _OUTSIDE.sub("_", route.upper())


def routes_from_spec(routes: Iterable[BoxRoute]) -> dict[str, str]:
    """Route name to base URL, from an ``EngineRunSpec``'s ``routes``."""
    return {r.route: r.base_url.rstrip("/") for r in routes}


def tool_route_env(bound: Iterable[str], routes: Mapping[str, str]) -> dict[str, str]:
    """The ``OAF_ROUTE_*`` settings of the routes in ``bound`` that the run has. A bound route the
    run does not have is left out: the tool then fails on its own, as with any missing route.

    The setting's name is not collision-free (``free.a-b.example.com`` and
    ``free.a.b-example.com`` share one), so two distinct routes that would share a name are both
    left out rather than one silently replacing the other (fail closed); the tool sees neither."""
    names: dict[str, set[str]] = {}
    for r in bound:
        if r in routes:
            names.setdefault(route_env_name(r), set()).add(r)
    return {name: routes[next(iter(rs))] for name, rs in names.items() if len(rs) == 1}
