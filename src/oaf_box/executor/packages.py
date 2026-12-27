# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The tools of one workflow step: its own pin's package and its own routes, and nothing else
(M09 *Amendments (2026-11-29, OpenAgenticFramework#671)* item 1; oaf-box#96).

``StepLibrary.for_step(pin, routes)`` is asked once per step, before any of its items. It prepares
the pin's package the first time the pin is used in this box, verified exactly as an agent box
verifies it (the runner-supplied trust root, the signature, the identity digest, installed offline),
and answers a runner that holds **that package alone** and **these routes alone**. A package
refused once stays refused for the box's life; it is never installed twice.

``step_routes`` is what a step's routes must be before any is used: each one of the connection its
node names (``StepAssignment.connection_id``, M09 *Amendments (2026-12-26,
OpenAgenticFramework#31)*), and each address **this box's own broker, under the route's own name**.
Otherwise the broker token, which a tool sends to whatever address it is given, could be sent to
another route or another host.
"""

import asyncio
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from oaf_kernel.contracts.m05_tools import PackageMount
from oaf_kernel.contracts.m09_orchestrator import StepRoute, ToolPin
from oaf_kernel.errors import ApiError

from oaf_box.executor.tools import ItemFailed, ToolRunnerLike
from oaf_box.library import TRUST_DIR, BoxToolRunner, read_trust_root

__all__ = ["RunTools", "StepLibrary", "step_routes"]

#: A connection route's name, ``<connection_id>.<template>``, as the broker matches it: one dot, no
#: ``/``, ``?`` or ``%``, so a name can never carry a path to another route.
_ROUTE_NAME = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class RunTools(Protocol):
    """Where a step's tools come from (``StepLibrary`` in a box)."""

    async def for_step(
        self, pin: ToolPin | None, routes: Mapping[str, str], timeout_s: float
    ) -> ToolRunnerLike: ...


def step_routes(
    routes: Sequence[StepRoute], broker_url: str | None, connection_id: str | None
) -> dict[str, str]:
    """The step's routes as name to base URL, or ``ItemFailed`` when any is not a route of the
    node's own ``connection_id``, on this box's own broker, under its own name. All or none: a step
    is never run with some of them."""
    given: dict[str, str] = {}
    for route in routes:
        own = f"{broker_url}/c/{route.route}"
        named = _ROUTE_NAME.fullmatch(route.route) is not None and route.route not in given
        # The name is what the broker reads, so the name is compared, not only the field beside it.
        mine = route.connection_id == connection_id == route.route.partition(".")[0]
        if broker_url is None or not mine or not named or route.base_url.rstrip("/") != own:
            raise ItemFailed("route_refused", "broker.destination_not_bound")
        given[route.route] = own
    return given


class StepLibrary:
    """``base`` is the box's runner with nothing prepared and no route: what every step starts
    from. ``trust_dir`` is where the runner mounts the trust root."""

    def __init__(self, base: BoxToolRunner, *, trust_dir: Path = TRUST_DIR) -> None:
        self._base = base
        self._trust_dir = trust_dir
        self._prepared: dict[tuple[str, str, str], asyncio.Task[BoxToolRunner | ApiError]] = {}

    async def for_step(
        self, pin: ToolPin | None, routes: Mapping[str, str], timeout_s: float
    ) -> ToolRunnerLike:
        """The step's runner, or ``ItemFailed`` with the library's code (``timeout`` when the
        package is not ready in ``timeout_s``; the install goes on, for a later attempt)."""
        if pin is None:
            return self._base.with_routes(routes)
        if pin.package is None and pin.package_version is None:
            # A built-in, or an imported API's or MCP server's tool, which a step cannot run in
            # this slice: ``tool.not_found``, before a person is asked to approve it.
            known = {(d.tool_id, d.schema_version) for d in self._base.descriptors}
            builtin = pin.identity_digest is None and (pin.tool_id, pin.schema_version) in known
            if not builtin:
                raise ItemFailed("tool_error", "tool.not_found")
            return self._base.with_routes(routes)
        if pin.package is None or pin.package_version is None or pin.identity_digest is None:
            # A package named by halves is not a built-in and cannot be verified.
            raise ItemFailed("tool_error", "package.not_found")
        key = (pin.identity_digest, pin.package, pin.package_version)
        task = self._prepared.get(key)
        if task is None:
            task = asyncio.create_task(self._prepare(*key))
            self._prepared[key] = task
        try:
            prepared = await asyncio.wait_for(asyncio.shield(task), timeout_s)
        except TimeoutError:
            raise ItemFailed("timeout") from None
        if isinstance(prepared, ApiError):
            raise ItemFailed("tool_error", prepared.code)
        wanted = (pin.tool_id, pin.schema_version, pin.identity_digest)
        if not any(
            (d.tool_id, d.schema_version, d.identity_digest) == wanted for d in prepared.descriptors
        ):
            # Not in the package it is pinned to: refused before a person is asked to approve it.
            raise ItemFailed("tool_error", "tool.not_found")
        return prepared.with_routes(routes)

    async def _prepare(self, digest: str, package: str, version: str) -> BoxToolRunner | ApiError:
        runner = self._base.with_routes({})
        try:
            mount = PackageMount(
                package=package,
                package_version=version,
                identity_digest=digest,
                # The runner's M18 handles, which a box never sees: the names it writes into the
                # mount. Nothing reads them here.
                archive_object="package.oafx",
                signature_objects=("package.oafx.sig",),
            )
            await runner.prepare_box([mount], read_trust_root(self._trust_dir))
        except ApiError as refused:
            return refused
        except ValueError:  # an identity digest that is not one
            return ApiError("package.digest_mismatch", status=500)
        except OSError:
            return ApiError("platform.internal", status=500)
        return runner
