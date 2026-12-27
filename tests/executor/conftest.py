# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The step executor's lab: a workflow run on the kernel's fake orchestrator behind ``FakeApi``,
a box client holding a claim of it, and a stub tool library that counts every effect.

Every token is planted; none is a credential."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m05_tools import (
    ReconcileOutcome,
    ToolCall,
    ToolDescriptor,
    ToolError,
    ToolResult,
)
from oaf_kernel.contracts.m08_workflows import NodeKindRef
from oaf_kernel.contracts.m09_orchestrator import (
    Item,
    ItemsRef,
    PendingActionFilter,
    StepAssignment,
    StepRoute,
    ToolPin,
)
from oaf_kernel.fakes.m09_orchestrator import ToolUseSetting
from oaf_kernel.ids import new_id
from oaf_kernel.pagination import PageParams

from oaf_box.agent.client import BoxClient, new_http_client
from oaf_box.agent.tokens import BoxTokens
from oaf_box.executor import ExecutorLoop
from tests.fake_api import FakeApi

WRITE = ToolPin(
    package="acme/issues",
    package_version="1.0.0",
    tool_id="acme.create_issue",
    schema_version=1,
    identity_digest="sha256:" + "a" * 64,
)
READ = ToolPin(
    package="acme/issues",
    package_version="1.0.0",
    tool_id="acme.get_issue",
    schema_version=1,
    identity_digest="sha256:" + "a" * 64,
)
_OBJECT: dict[str, Any] = {"type": "object"}


def descriptor(
    pin: ToolPin, *, effect: str, reconcile: bool = False, **extra: Any
) -> ToolDescriptor:
    return ToolDescriptor(
        tool_id=pin.tool_id,
        name=pin.tool_id,
        schema_version=pin.schema_version,
        input_schema=_OBJECT,
        output_schema=_OBJECT,
        effect=effect,  # type: ignore[arg-type]
        accepts_idempotency_key=True,
        reconcile_operation=f"{pin.tool_id}.find" if reconcile else None,
        source="extension",
        package=pin.package,
        package_version=pin.package_version,
        identity_digest=pin.identity_digest,
        **extra,
    )


class BoxLost(Exception):
    """The box died: raised by the stub after the effect, before anything was reported."""


@dataclass
class StubTools:
    """A tool library whose tools count their effects, keyed by idempotency key when given."""

    tools: tuple[ToolDescriptor, ...]
    effects: list[dict[str, Any]] = field(default_factory=list)
    keys: list[str | None] = field(default_factory=list)
    reconciles: int = 0
    #: After the effect: raise this (a lost box) instead of answering.
    crash_after_call: bool = False
    #: The answer of the next calls; an output by default.
    answer: Callable[[ToolCall], ToolResult] | None = None
    #: What a reconcile finds.
    found: str = "done"

    @property
    def descriptors(self) -> tuple[ToolDescriptor, ...]:
        return self.tools

    async def for_step(
        self, pin: ToolPin | None, routes: dict[str, str], timeout_s: float
    ) -> "StubTools":
        return self

    async def execute(self, call: ToolCall) -> ToolResult:
        self.effects.append(call.input)
        self.keys.append(call.idempotency_key)
        if self.crash_after_call:
            raise BoxLost()
        if self.answer is not None:
            return self.answer(call)
        return ToolResult(output={"issue": len(self.effects), **call.input}, untrusted=False)

    async def reconcile(self, call: ToolCall) -> ReconcileOutcome:
        self.reconciles += 1
        if self.found == "done":
            return ReconcileOutcome(
                outcome="done",
                result=ToolResult(output={"issue": 1, **call.input}, untrusted=False),
            )
        return ReconcileOutcome(outcome=self.found)  # type: ignore[arg-type]


def failing(code: str) -> Callable[[ToolCall], ToolResult]:
    return lambda call: ToolResult(error=ToolError(code=code, message="planted"), untrusted=False)


def assignment(
    kind: str,
    items: list[Item] | ItemsRef,
    settings: list[dict[str, Any]] | dict[str, Any] | ItemsRef,
    *,
    mode: str = "per_item",
    tool: ToolPin | None = None,
    threshold: int = 10 * 1_048_576,
    timeout_s: int = 300,
    routes: list[StepRoute] | None = None,
    connection_id: str | None = None,
) -> StepAssignment:
    """The node names ``connection_id``, by default the one its first route is of."""
    if connection_id is None and routes:
        connection_id = routes[0].connection_id
    return StepAssignment(
        step_id=new_id("stp"),
        node_id=kind.replace(".", "_"),
        node_kind=NodeKindRef(slug=kind, version=1),
        mode=mode,  # type: ignore[arg-type]
        items=items,
        resolved_settings=settings,
        tool=tool,
        code=None,
        attempt=1,
        timeout_s=timeout_s,
        item_reference_threshold_bytes=threshold,
        connection_id=connection_id,
        routes=routes or [],
    )


@dataclass
class Lab:
    api: FakeApi
    run_id: str
    tmp: Path
    clients: list[BoxClient] = field(default_factory=list)

    def box(self, *, reclaim: bool = False) -> BoxClient:
        """A box client holding the run's current claim (a new claim when ``reclaim``)."""
        token, fencing = self.api.reclaim(self.run_id) if reclaim else self.api.claim(self.run_id)
        run_dir = self.tmp / f"run-{len(self.clients)}"
        run_dir.mkdir(parents=True)
        (run_dir / "run_token").write_text(token)
        (run_dir / "fencing").write_text(str(fencing))
        from tests.fake_api import box_env

        tokens = BoxTokens.load(run_dir, box_env(self.run_id))
        client = BoxClient(tokens, new_http_client(self.api.transport))
        client.events.sleep = self.api.sleep
        self.clients.append(client)
        return client

    def executor(self, client: BoxClient, tools: StubTools) -> ExecutorLoop:
        return ExecutorLoop(client, tools, sleep=self.api.sleep)

    async def status(self) -> str:
        return (await self.api.orchestrator.get_run(self.api.admin, self.run_id)).status

    async def pending(self, kind: str) -> list[Any]:
        page = await self.api.orchestrator.list_pending_actions(
            self.api.admin,
            PendingActionFilter(kind=kind, run_id=self.run_id),  # type: ignore[arg-type]
            PageParams(),
        )
        return list(page.items)

    def allow(
        self,
        pin: ToolPin,
        *,
        approval_off: bool,
        reconcile: bool,
        safe_after_untrusted: bool = False,
    ) -> None:
        self.api.orchestrator.add_tool(
            pin,
            ToolUseSetting(
                effect="write_act",
                approval_off=approval_off,
                safe_after_untrusted=safe_after_untrusted,
                has_reconcile=reconcile,
                accepts_idempotency_key=True,  # as ``descriptor`` declares
            ),
        )


@pytest.fixture
async def lab(tmp_path: Path) -> AsyncIterator[Lab]:
    api = FakeApi()
    run_id = await api.start_workflow()
    made = Lab(api, run_id, tmp_path)
    yield made
    for client in made.clients:
        await client.events.aclose()
        await client._http.aclose()
