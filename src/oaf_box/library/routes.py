# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Route base URLs, as a tool sees them (ADR 0002 rule 11; M10 ``/c/<route>``).

A box reaches the outside only through broker routes. Each route a tool is bound to reaches the
tool as one environment variable, ``OAF_ROUTE_<NAME>=http://broker:<port>/c/<route>``, where
``<NAME>`` is the route name upper-cased with every character outside ``A-Z 0-9`` written ``_``
(``conn_1a2b.github_api`` is ``OAF_ROUTE_CONN_1A2B_GITHUB_API``). A tool is given **only its own
routes**, and ``OAF_BROKER_TOKEN`` only when it has at least one: never the run token, never another
tool's route, never the box's own environment.
"""

import re
from collections.abc import Iterable, Mapping

from oaf_kernel.contracts.m07_engines import BoxRoute

__all__ = [
    "BROKER_TOKEN_ENV",
    "FREE_ROUTE_PREFIX",
    "ROUTE_ENV_PREFIX",
    "credential_free_route",
    "route_env_name",
    "routes_from_spec",
]

ROUTE_ENV_PREFIX = "OAF_ROUTE_"
#: The broker token's setting, the same name the box agent reads it from (``BoxTokens``).
BROKER_TOKEN_ENV = "OAF_BROKER_TOKEN"
#: A credential-free route's name is this prefix and the host (worker ruling, oaf-box#3).
FREE_ROUTE_PREFIX = "free."
_OUTSIDE = re.compile(r"[^A-Z0-9]")


def credential_free_route(host: str) -> str:
    """The route name of the credential-free route to ``host`` (a lowercase DNS name)."""
    if not host or host != host.lower():
        raise ValueError("a host is a lowercase DNS name")
    return FREE_ROUTE_PREFIX + host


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
