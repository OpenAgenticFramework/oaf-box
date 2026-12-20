# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""M05's in-box tool library (P3-1b): verify and install packages at box start, run tools.

The public API, all of it (what ``oaf-engines``, the built-in package, the MCP client, ingestion
and the assistant's tools build on):

* ``BoxToolRunner(builtins=..., routes=..., tool_routes=..., broker_token=..., packages_dir=...,
  venv_root=..., box=..., timeout_s=...)``, the kernel's ``ToolRunner``: ``prepare_box(mounts,
  trust)``, ``execute(call) -> ToolResult``, ``reconcile(call) -> ReconcileOutcome``, and
  ``descriptors``;
* ``read_trust_root(trust_dir)``, the runner-supplied trust root (``/oaf/trust/trust.json``), and
  ``BoxPlatform``, the image's Python, ABI and architecture;
* ``routes_from_spec(spec.routes)`` and ``route_env_name(route)``: a tool's routes reach it as
  ``OAF_ROUTE_<NAME>`` and nothing else does;
* ``Ledger(client)`` and ``outcome_of(result)``: ``beginOperation`` / ``completeOperation`` for the
  library's callers (the library itself writes no ledger row and decides no approval);
* ``masking``: ``masking.install(broker_token, run_token)`` first, ``masking.remember(minted)``
  for a value read later.

**Writing a package tool.** A tool is the ``oaf.tools`` entry point named as the manifest's tool,
called as ``tool(input: dict, **kwargs) -> dict`` in the package's own venv. ``kwargs`` holds
``oaf_idempotency_key`` only when the manifest says the tool accepts one. It reaches the outside
only through its ``OAF_ROUTE_<NAME>`` base URLs, sending ``OAF_BROKER_TOKEN`` as its credential. To
fail on purpose it raises an exception with an ``oaf_error_code`` attribute naming a catalogued
code (``str(exc)`` is the message the agent sees); anything else it raises is
``platform.internal``. A reconcile tool answers ``{"outcome": "done" | "not_done" | "unknown",
"result": {...}}``.

Everything else in this package is internal.
"""

from oaf_box.library import masking
from oaf_box.library.ledger import Ledger, outcome_of
from oaf_box.library.prepare import (
    PACKAGES_DIR,
    TRUST_DIR,
    BoxPlatform,
    read_trust_root,
)
from oaf_box.library.routes import (
    HOST_WAIT_S,
    WEB_ACCESS_ENV,
    route_env_name,
    routes_from_spec,
    web_access_routes,
)
from oaf_box.library.runner import IDEMPOTENCY_ARGUMENT, VENV_ROOT, BoxToolRunner

__all__ = [
    "IDEMPOTENCY_ARGUMENT",
    "PACKAGES_DIR",
    "TRUST_DIR",
    "VENV_ROOT",
    "BoxPlatform",
    "BoxToolRunner",
    "Ledger",
    "masking",
    "outcome_of",
    "read_trust_root",
    "route_env_name",
    "HOST_WAIT_S",
    "WEB_ACCESS_ENV",
    "web_access_routes",
    "routes_from_spec",
]
