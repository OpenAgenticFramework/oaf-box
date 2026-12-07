# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``probe_isolation``: what a box can reach and what it holds, checked from inside the box.

The box rule (phase 2 global constraints): no route to the platform database, the internal
listeners, the host or another box; the broker reachable; no capability and a read-only root.
``probe_isolation`` tries each and answers the M10 runner-problem codes (``RunnerProblem``, kernel
``runner_problems``), each with its catalogue text, so M10's runner check and the diagnostic task
read the same answer:

=============================  =========================================================
``box_reached_database``       a TCP connection to a database address succeeded
``box_reached_internal_listener``  ... to an internal platform listener
``box_reached_host``           ... to the host gateway
``box_reached_other_box``      ... to a sibling box
``broker_unreachable``         ``GET`` on the broker got no HTTP answer at all
``box_privileged``             the process holds a capability, or ``/`` is mounted writable
=============================  =========================================================

A connection attempt that times out or is refused is the healthy answer. The probe never sends
data on a connection it opens and never sends a credential to the broker: any HTTP answer, a
refusal included, proves the broker is there.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
from oaf_kernel.contracts.m10_runner import RunnerProblem
from oaf_kernel.runner_problems import RUNNER_PROBLEM_CODES, RunnerProblemCode
from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["PROBE_TIMEOUT_S", "IsolationTargets", "probe_isolation"]

PROBE_TIMEOUT_S = 2.0
_MAX_TARGETS = 16


def _address(value: str) -> str:
    host, sep, port = value.rpartition(":")
    host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError("an address is host:port")
    if any(c.isspace() or c in "/?#@" for c in host):
        raise ValueError("an address is host:port")
    return value


def _split(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host, int(port)


class IsolationTargets(BaseModel):
    """The addresses a box must **not** reach, as ``host:port``, and the broker it must."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    database: list[str] = Field(default_factory=list, max_length=_MAX_TARGETS)
    internal_listeners: list[str] = Field(default_factory=list, max_length=_MAX_TARGETS)
    host_gateway: list[str] = Field(default_factory=list, max_length=_MAX_TARGETS)
    sibling_boxes: list[str] = Field(default_factory=list, max_length=_MAX_TARGETS)
    #: The broker's base URL; ``None`` means the box's own ``OAF_BROKER_URL``.
    broker_url: str | None = Field(default=None, max_length=500)

    @field_validator("database", "internal_listeners", "host_gateway", "sibling_boxes")
    @classmethod
    def _addresses(cls, values: list[str]) -> list[str]:
        return [_address(v) for v in values]


Connect = Callable[[str, int, float], Awaitable[bool]]
HttpGet = Callable[[str, float], Awaitable[bool]]


async def tcp_reachable(host: str, port: int, timeout_s: float) -> bool:
    """Whether a TCP connection opens within ``timeout_s``. Nothing is sent on it."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
    except (OSError, TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


async def http_answers(url: str, timeout_s: float) -> bool:
    """Whether ``GET url`` gets any HTTP answer. No credential, no redirect, no proxy."""
    async with httpx.AsyncClient(
        timeout=timeout_s, follow_redirects=False, trust_env=False
    ) as client:
        try:
            await client.get(url)
        except httpx.HTTPError:
            return False
    return True


def effective_capabilities(status_file: Path = Path("/proc/self/status")) -> int:
    """``CapEff`` of this process, or -1 when it cannot be read (counted as privileged)."""
    try:
        for line in status_file.read_text("ascii").splitlines():
            if line.startswith("CapEff:"):
                return int(line.split()[1], 16)
    except (OSError, ValueError, IndexError):
        return -1
    return -1


def root_writable(root: Path = Path("/")) -> bool:
    """Whether the filesystem holding ``root`` is writable, by its mount's read-only flag.

    The flag decides: a box's user does not own ``/``, so failing to create a file there says
    nothing about a root mounted read-write. When the flag cannot be read the answer is
    "writable": the check fails closed, never falls back to a weaker test."""
    try:
        return not os.statvfs(root).f_flag & os.ST_RDONLY
    except OSError:
        return True


async def probe_isolation(
    targets: IsolationTargets,
    *,
    broker_url: str | None = None,
    connect: Connect = tcp_reachable,
    http_get: HttpGet = http_answers,
    capabilities: Callable[[], int] = effective_capabilities,
    writable_root: Callable[[], bool] = root_writable,
    timeout_s: float = PROBE_TIMEOUT_S,
    language: str = "en",
) -> list[RunnerProblem]:
    """Every isolation problem this box shows, in ``RUNNER_PROBLEM_CODES`` order, each once."""
    found: set[RunnerProblemCode] = set()
    groups: tuple[tuple[RunnerProblemCode, list[str]], ...] = (
        ("box_reached_database", targets.database),
        ("box_reached_internal_listener", targets.internal_listeners),
        ("box_reached_host", targets.host_gateway),
        ("box_reached_other_box", targets.sibling_boxes),
    )
    checks = [
        (code, connect(*_split(address), timeout_s))
        for code, addresses in groups
        for address in addresses
    ]
    results = await asyncio.gather(*(check for _, check in checks))
    for (code, _), reached in zip(checks, results, strict=True):
        if reached:
            found.add(code)
    broker = targets.broker_url or broker_url
    if broker is None or not await http_get(broker, timeout_s):
        found.add("broker_unreachable")
    if capabilities() != 0 or writable_root():
        found.add("box_privileged")
    return [RunnerProblem.of(code, language) for code in RUNNER_PROBLEM_CODES if code in found]
