# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A step's tools are its own pin's package and its own routes, and nothing else (oaf-box#96).

Every package here is really built, signed, verified and installed, every tool really runs in its
child process, and ``RunBroker`` is a real listener with **its own table** of which broker token may
use which route. The expected addresses are written out in each test, never read back from the
assignment, so a box that mixed two steps' routes cannot agree with itself here.

Every token and secret is planted; none is a credential."""

import asyncio
import dataclasses
import json
import logging
import urllib.parse
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from oaf_kernel.contracts.m05_tools import (
    PackageMount,
    ToolCall,
    ToolDescriptor,
    ToolError,
    ToolResult,
    TrustRoot,
)
from oaf_kernel.contracts.m09_orchestrator import (
    LedgerDecision,
    StepAssignment,
    StepResult,
    StepRoute,
    ToolPin,
)
from oaf_kernel.errors import ApiError
from oaf_kernel.packages.verify import root_fingerprint
from oaf_kernel.testing.m05_packages import TestKey, default_trust
from pydantic import SecretStr, ValidationError

from oaf_box.agent.client import BoxClient
from oaf_box.broker_access import DirectAccess
from oaf_box.builtin import build as builtin_build
from oaf_box.executor import ExecutorLoop, StepLibrary, box_tool_runner
from oaf_box.executor.packages import step_routes
from oaf_box.executor.tools import ItemFailed, StepTools
from oaf_box.library import BoxPlatform, BoxToolRunner
from oaf_box.tools import BuiltinToolRunner
from oaf_box.tools.catalogue import builtin_tools
from tests.builtin.broker import FakeBroker, _broker, serving
from tests.executor.conftest import BoxLost, Lab, StubTools, assignment, descriptor
from tests.library.packages import Built, build, manifest, mount, tool, wheel

TOKEN_ONE = "planted-broker-token-run-one"
TOKEN_TWO = "planted-broker-token-run-two"
#: What the brokers below put on the way out for a route. It exists nowhere else.
SECRETS = {
    "con_alpha.github_api": "planted-upstream-secret-alpha",
    "con_beta.github_api": "planted-upstream-secret-beta",
    "con_delta.github_api": "planted-upstream-secret-delta",
    "con_alpha.http": "planted-upstream-secret-http-alpha",
    "con_beta.http": "planted-upstream-secret-http-beta",
}

SOURCE = """
import base64
import os
import urllib.request


class Meant(Exception):
    def __init__(self, code, message=""):
        super().__init__(message)
        self.oaf_error_code = code


def oaf_env():
    return {k: v for k, v in os.environ.items() if k.startswith("OAF_")}


def _touch(given):
    if "record" in given:
        with open(given["record"], "a") as handle:
            handle.write("ran\\n")


def seen(given):
    _touch(given)
    return {"env": oaf_env()}


def plain(given):
    _touch(given)
    return {"env": oaf_env()}


def act(given):
    _touch(given)
    return {"env": oaf_env()}


def lost(given):
    _touch(given)
    raise Meant("tool.outcome_unknown")


def find_lost(given):
    routes = sorted(k + "=" + v for k, v in oaf_env().items() if k.startswith("OAF_ROUTE_"))
    return {"outcome": "done", "result": {"found_through": routes}}


def leak(given):
    token = os.environ.get("OAF_BROKER_TOKEN", "none")
    hidden = base64.b64encode(token.encode()).decode()
    if given.get("fail"):
        raise Meant("github.not_found", token + " " + hidden + " " + token.encode().hex())
    return {"plain": token, "b64": hidden, "hex": token.encode().hex()}


def fetch(given):
    [base] = [v for k, v in os.environ.items() if k.startswith("OAF_ROUTE_")]
    request = urllib.request.Request(
        base + given["path"],
        headers={"Authorization": "Bearer " + os.environ["OAF_BROKER_TOKEN"]},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return {"status": answer.status}
    except urllib.error.HTTPError as refused:
        return {"status": refused.code, "body": refused.read().decode()}
"""

TOOLS = (
    tool("acme.seen", connection_kind="github_token"),
    tool("acme.plain"),
    tool("acme.act", effect="write_act", connection_kind="github_token"),
    tool(
        "acme.lost",
        effect="write_act",
        connection_kind="github_token",
        reconcile_operation="acme.find_lost",
    ),
    tool("acme.find_lost", connection_kind="github_token"),
    tool("acme.leak", connection_kind="github_token"),
    tool("acme.fetch", connection_kind="github_token"),
)


class RunBroker(FakeBroker):
    """A broker that knows, on its own, which run's token may use which route, and injects the
    route's secret only on its way out."""

    def __init__(self, bound: Mapping[str, set[str]]) -> None:
        super().__init__("")
        self.bound = bound
        self.injected: list[str] = []
        self.refused: list[tuple[str, str]] = []

    def _answer(
        self, method: str, raw_path: str, headers: Mapping[str, str], body: bytes
    ) -> tuple[int, bytes, dict[str, str]]:
        path = urllib.parse.urlsplit(raw_path).path
        route, _, rest = path.removeprefix("/c/").partition("/")
        token = headers.get("authorization", "").removeprefix("Bearer ")
        if token not in self.bound:
            self.refused.append((token, route))
            return _broker(401, "broker.token_invalid")
        if ".." in rest or route not in self.bound[token]:
            self.refused.append((token, path))
            return _broker(403, "broker.destination_not_bound")
        self.injected.append(SECRETS[route])
        data = json.dumps({"from": route, "path": "/" + rest}).encode()
        return 200, data, {"Content-Type": "application/json"}


@pytest.fixture
def broker() -> Iterator[RunBroker]:
    fake = RunBroker(
        {
            TOKEN_ONE: {"con_alpha.github_api", "con_beta.github_api", "con_alpha.http"},
            TOKEN_TWO: {"con_beta.http", "con_delta.github_api"},
        }
    )
    with serving(fake) as running:
        yield running  # type: ignore[misc]


@dataclass
class World:
    """One box of one run: its mounted packages, its trust root, and the executor over both."""

    lab: Lab
    root: Path
    packages: Path
    broker: RunBroker
    trust: TrustRoot
    token: str = TOKEN_ONE
    prepares: int = 0

    def package(self, tools: Any = TOOLS, *, root: TestKey | None = None, **kwargs: Any) -> Built:
        points = {t["name"]: f"{kwargs['dist']}:{t['name'].split('.', 1)[1]}" for t in tools}
        dist = kwargs.pop("dist")
        tamper = kwargs.pop("tamper", False)
        source = kwargs.pop("source", SOURCE)
        house = [wheel(dist, "1.0.0", {f"{dist}/__init__.py": source}, entry_points=points)]
        work = self.root / f"build-{len(list(self.root.glob('build-*')))}"
        work.mkdir()
        extra = {} if root is None else {"root": root}
        return build(work, manifest(tools, **kwargs), house, tamper=tamper, **extra)

    def mounted(self, **kwargs: Any) -> PackageMount:
        return mount(self.packages, self.package(**({"dist": "acme_steps"} | kwargs)))

    def client(self) -> BoxClient:
        client = self.lab.box(reclaim=bool(self.lab.clients))
        client.tokens = dataclasses.replace(
            client.tokens, broker_url=self.broker.url, broker_token=SecretStr(self.token)
        )
        return client

    def library(self, trust_dir: Path | None = None) -> StepLibrary:
        if trust_dir is None:
            trust_dir = self.root / "trust"
            trust_dir.mkdir(exist_ok=True)
            (trust_dir / "trust.json").write_text(self.trust.model_dump_json())
        world = self

        class Counted(BoxToolRunner):
            async def prepare_box(self, mounts: list[PackageMount], trust: TrustRoot) -> None:
                world.prepares += 1
                await super().prepare_box(mounts, trust)

        token = SecretStr(self.token)
        base = Counted(
            builtins=BuiltinToolRunner(broker_token=token, broker_access=DirectAccess()),
            broker_token=token,
            broker_access=DirectAccess(),
            packages_dir=self.packages,
            venv_root=self.root / "venvs",
        )
        return StepLibrary(base, trust_dir=trust_dir)

    async def run(
        self, *steps: StepAssignment, library: StepLibrary | None = None
    ) -> list[StepResult]:
        for step in steps:
            self.lab.api.orchestrator.assign_step(self.lab.run_id, step)
        loop = ExecutorLoop(self.client(), library or self.library(), sleep=self.lab.api.sleep)
        await loop.run()
        return self.lab.api.orchestrator.step_results(self.lab.run_id)

    def route(self, name: str) -> StepRoute:
        return StepRoute(
            route=name,
            base_url=f"{self.broker.url}/c/{name}",
            connection_id=name.partition(".")[0],
        )

    @property
    def venvs(self) -> list[Path]:
        found = self.root / "venvs"
        return list(found.iterdir()) if found.is_dir() else []

    def said(self) -> str:
        """Everything the box sent to the platform: bodies and events, with no header."""
        bodies = [r.content.decode("utf-8", "replace") for r in self.lab.api.requests]
        events = [e.model_dump_json() for e in self.lab.api.received]
        return "\n".join(bodies + events)


@pytest.fixture
async def world(lab: Lab, tmp_path: Path, broker: RunBroker) -> AsyncIterator[World]:
    packages = tmp_path / "packages"
    packages.mkdir()
    yield World(lab, tmp_path, packages, broker, default_trust())


def pin(mounted: PackageMount, tool_id: str, schema_version: int = 1) -> ToolPin:
    return ToolPin(
        package=mounted.package,
        package_version=mounted.package_version,
        tool_id=tool_id,
        schema_version=schema_version,
        identity_digest=mounted.identity_digest,
    )


def call(tool_pin: ToolPin | None, args: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    return assignment(
        "tool.call", [{"n": 1}], [{"args": args or {}}], tool=tool_pin, **kwargs
    ).model_copy(update={"node_id": f"node_{id(kwargs)}"})


def failed(result: StepResult) -> tuple[str, dict[str, Any]]:
    """The one failure of a step, whole or of its one item, and that nothing was delivered."""
    assert result.status == "failed"
    errors = [result.error] if result.error is not None else list(result.item_errors)
    [error] = errors
    assert error is not None
    assert not any(result.outputs.values())
    return error.code, error.details


# ------------------------------------------------------------------ isolation between nodes


async def test_each_step_is_given_its_own_nodes_route_and_no_other(world: World) -> None:
    """Three nodes of one run use one tool: one on connection alpha, one on beta, one on none.
    The child's **whole** ``OAF_`` environment is compared with what is written here."""
    seen = pin(world.mounted(), "acme.seen")
    alpha, beta, none, again = await world.run(
        call(seen, routes=[world.route("con_alpha.github_api")]),
        call(seen, routes=[world.route("con_beta.github_api")]),
        call(seen),
        call(seen, routes=[world.route("con_alpha.github_api")]),
    )
    at = world.broker.url
    of_alpha = {
        "OAF_ROUTE_CON_ALPHA_GITHUB_API": f"{at}/c/con_alpha.github_api",
        "OAF_BROKER_TOKEN": "[redacted]",
    }
    of_beta = {
        "OAF_ROUTE_CON_BETA_GITHUB_API": f"{at}/c/con_beta.github_api",
        "OAF_BROKER_TOKEN": "[redacted]",
    }

    def env(result: StepResult) -> dict[str, str]:
        [item] = result.outputs["main"]
        found = dict(item["env"])
        if "OAF_BROKER_TOKEN" in found:
            assert TOKEN_ONE not in found["OAF_BROKER_TOKEN"]
            found["OAF_BROKER_TOKEN"] = "[redacted]"
        return found

    assert env(alpha) == of_alpha
    assert env(beta) == of_beta
    # No connection, no route: not even the broker token.
    assert env(none) == {}
    assert env(again) == of_alpha


async def test_a_tool_that_takes_no_connection_is_given_no_route(world: World) -> None:
    plain = pin(world.mounted(), "acme.plain")
    [result] = await world.run(call(plain, routes=[world.route("con_alpha.github_api")]))
    assert result.outputs["main"] == [{"env": {}}]


async def test_a_write_and_its_reconcile_use_the_steps_own_route(world: World) -> None:
    """The write's outcome is unknown; M9 says reconcile; the checker looks through the same one
    connection, and not through the one the step before it used."""
    mounted = world.mounted()
    record = world.root / "effects"
    act, lost = pin(mounted, "acme.act"), pin(mounted, "acme.lost")
    for each, reconcile in ((act, False), (lost, True)):
        # The first write's answer makes the run untrusted; the second must not ask a person here.
        world.lab.allow(each, approval_off=True, reconcile=reconcile, safe_after_untrusted=True)
    first, second = await world.run(
        call(act, routes=[world.route("con_alpha.github_api")]),
        call(lost, {"record": str(record)}, routes=[world.route("con_beta.github_api")]),
    )
    [item] = first.outputs["main"]
    assert [k for k in item["env"] if k.startswith("OAF_ROUTE_")] == [
        "OAF_ROUTE_CON_ALPHA_GITHUB_API"
    ]
    [found] = second.outputs["main"]
    assert found == {
        "found_through": [f"OAF_ROUTE_CON_BETA_GITHUB_API={world.broker.url}/c/con_beta.github_api"]
    }
    assert record.read_text() == "ran\n"  # the effect was made once


async def test_a_step_cannot_walk_from_its_route_to_another_nodes(world: World) -> None:
    """The path is the workflow's own data. It is sent under the step's route and the broker
    refuses the walk: nothing is injected, for either connection."""
    fetch = pin(world.mounted(), "acme.fetch")
    good, walk = await world.run(
        call(fetch, {"path": "/repos/a"}, routes=[world.route("con_alpha.github_api")]),
        call(
            fetch,
            {"path": "/../con_beta.github_api/repos/b"},
            routes=[world.route("con_alpha.github_api")],
        ),
    )
    assert good.outputs["main"] == [{"status": 200}]
    assert walk.outputs["main"][0]["status"] == 403
    assert world.broker.injected == [SECRETS["con_alpha.github_api"]]


# ------------------------------------------------------------------ routes that are not the box's


def _bad_routes(url: str) -> dict[str, tuple[str, str]]:
    """``(route, base_url)`` a ``StepRoute`` admits and a box must not use."""
    port = url.rsplit(":", 1)[1]
    return {
        "another-nodes-address": ("con_alpha.github_api", f"{url}/c/con_beta.github_api"),
        "another-host": ("con_alpha.github_api", "http://evil.invalid/c/con_alpha.github_api"),
        "another-port": ("con_alpha.github_api", "http://127.0.0.1:1/c/con_alpha.github_api"),
        "a-user": ("con_alpha.github_api", f"http://u@127.0.0.1:{port}/c/con_alpha.github_api"),
        "https": ("con_alpha.github_api", f"https://127.0.0.1:{port}/c/con_alpha.github_api"),
        "below-it": ("con_alpha.github_api", f"{url}/c/con_alpha.github_api/../con_beta.http"),
        "a-query": ("con_alpha.github_api", f"{url}/c/con_alpha.github_api?x="),
        "no-c": ("con_alpha.github_api", f"{url}/con_alpha.github_api"),
        "no-broker-spelled": ("con_alpha.github_api", "None/c/con_alpha.github_api"),
        "walking-name": (
            "con_alpha.github_api/../con_beta.github_api",
            f"{url}/c/con_alpha.github_api/../con_beta.github_api",
        ),
        "encoded-name": (
            "con_alpha.github_api%2f..%2fcon_beta.github_api",
            f"{url}/c/con_alpha.github_api%2f..%2fcon_beta.github_api",
        ),
    }


@pytest.mark.parametrize("case", sorted(_bad_routes("http://127.0.0.1:1")))
async def test_a_route_that_is_not_this_boxs_own_is_refused_before_anything_runs(
    world: World, case: str
) -> None:
    """Refused whole: the good route beside it is not used either, the tool does not run, its
    package is not even prepared, and the broker hears nothing."""
    mounted = world.mounted()
    record = world.root / "ran"
    name, base_url = _bad_routes(world.broker.url)[case]
    bad = StepRoute(route=name, base_url=base_url, connection_id="con_alpha")
    good = world.route("con_alpha.other")
    [result] = await world.run(
        call(pin(mounted, "acme.seen"), {"record": str(record)}, routes=[good, bad])
    )
    assert failed(result) == (
        "step.tool_error",
        {"reason": "route_refused", "tool_code": "broker.destination_not_bound"},
    )
    assert not record.exists()
    assert world.venvs == []
    assert world.broker.injected == [] and world.broker.refused == []


def test_step_routes_admits_the_boxs_own_and_needs_a_broker() -> None:
    route = StepRoute(
        route="con_a.http", base_url="http://broker:8080/c/con_a.http/", connection_id="con_a"
    )
    assert step_routes([route], "http://broker:8080", "con_a") == {
        "con_a.http": "http://broker:8080/c/con_a.http"
    }
    assert step_routes([], None, None) == {}
    assert step_routes([], None, "con_a") == {}
    spelled = route.model_copy(update={"base_url": "None/c/con_a.http"})
    for routes, url in (
        ([route], None),
        ([spelled], None),
        ([route, route], "http://broker:8080"),
    ):
        with pytest.raises(ItemFailed) as refused:
            step_routes(routes, url, "con_a")
        assert refused.value.tool_code == "broker.destination_not_bound"


@pytest.mark.parametrize("named", ["con_b", "con", "", None])
def test_step_routes_refuses_a_route_of_a_connection_the_node_does_not_name(
    named: str | None,
) -> None:
    """The route is whole and this box's own; only its connection is not the node's."""
    route = StepRoute(
        route="con_a.http", base_url="http://broker:8080/c/con_a.http", connection_id="con_a"
    )
    # The same route under the node's own connection id, its name still another's: the name is what
    # the broker reads.
    relabelled = route.model_copy(update={"connection_id": named})
    for given in (route, relabelled):
        with pytest.raises(ItemFailed) as refused:
            step_routes([given], "http://broker:8080", named)
        assert refused.value.tool_code == "broker.destination_not_bound"


async def test_a_step_whose_routes_are_another_connections_fails_before_anything_runs(
    world: World,
) -> None:
    """The box's own check, beside the model's: a step object that got past it. The routes agree
    with each other, and this broker would serve them to this run."""
    mounted = world.mounted()
    record = world.root / "ran"
    wrong = call(
        pin(mounted, "acme.seen"),
        {"record": str(record)},
        routes=[world.route("con_beta.github_api"), world.route("con_beta.http")],
    ).model_copy(update={"connection_id": "con_alpha"})
    loop = ExecutorLoop(world.client(), world.library(), sleep=world.lab.api.sleep)
    assert failed(await loop.run_step(wrong)) == (
        "step.tool_error",
        {"reason": "route_refused", "tool_code": "broker.destination_not_bound"},
    )
    assert not record.exists() and world.venvs == []
    assert world.broker.injected == [] and world.broker.refused == []


async def test_a_step_sent_with_another_connections_routes_is_refused_as_it_is_read(
    world: World,
) -> None:
    """The same step on the wire: the model refuses it, so no part of it is run."""
    step = call(THIRD_PARTY, routes=[world.route("con_beta.github_api")]).model_copy(
        update={"connection_id": "con_alpha"}
    )
    world.lab.api.orchestrator.assign_step(world.lab.run_id, step)
    with pytest.raises(ValidationError, match="the connection its node names"):
        await world.client().get_step_work("one")


async def test_another_runs_route_is_refused_and_nothing_is_injected(world: World) -> None:
    """A box cannot tell whose run a route is of: the broker does, from the box's own token. Run
    one is (wrongly) handed the route ``con_delta``, which this broker binds to run two only."""
    mounted = world.mounted()
    fetch = pin(mounted, "acme.fetch")
    own, stolen = await world.run(
        call(fetch, {"path": "/x"}, routes=[world.route("con_alpha.github_api")]),
        call(fetch, {"path": "/x"}, routes=[world.route("con_delta.github_api")]),
    )
    assert own.outputs["main"] == [{"status": 200}]
    [answer] = stolen.outputs["main"]
    assert answer["status"] == 403 and "broker.destination_not_bound" in answer["body"]
    assert world.broker.refused == [(TOKEN_ONE, "/c/con_delta.github_api/x")]
    assert world.broker.injected == [SECRETS["con_alpha.github_api"]]


async def test_two_runs_boxes_share_nothing(world: World, tmp_path: Path) -> None:
    """Two boxes of two runs, interleaved: each sees its own token's masking and its own route."""
    from tests.fake_api import FakeApi

    api = FakeApi()
    other_lab = Lab(api, await api.start_workflow(), tmp_path / "two")
    other = World(
        other_lab, tmp_path / "two", world.packages, world.broker, world.trust, token=TOKEN_TWO
    )
    mounted = world.mounted()
    seen = pin(mounted, "acme.seen")
    try:
        [one], [two] = await asyncio.gather(
            world.run(call(seen, routes=[world.route("con_alpha.github_api")])),
            other.run(call(seen, routes=[world.route("con_beta.github_api")])),
        )
    finally:
        for client in other_lab.clients:
            await client.events.aclose()
            await client._http.aclose()
    for result, name in ((one, "CON_ALPHA"), (two, "CON_BETA")):
        [item] = result.outputs["main"]
        assert [k for k in item["env"] if k.startswith("OAF_ROUTE_")] == [
            f"OAF_ROUTE_{name}_GITHUB_API"
        ]


# ------------------------------------------------------------------ no secret value anywhere


@pytest.mark.parametrize("fail", [False, True], ids=["output", "error"])
async def test_no_secret_value_is_in_the_box_its_reports_or_its_logs(
    world: World, caplog: pytest.LogCaptureFixture, fail: bool
) -> None:
    """The tool tries to hand its broker token back, plain, base64 and hex, as output and as an
    error's text; and it uses its route, so the upstream secret is really injected meanwhile. The
    bound secret never enters the box at all, the broker token never leaves it."""
    import base64

    caplog.set_level(logging.DEBUG)
    mounted = world.mounted()
    use, leak = pin(mounted, "acme.fetch"), pin(mounted, "acme.leak")
    route = [world.route("con_alpha.github_api")]
    used, leaked = await world.run(
        call(use, {"path": "/x"}, routes=route), call(leak, {"fail": fail}, routes=route)
    )
    assert used.status == "succeeded"
    assert world.broker.injected == [SECRETS["con_alpha.github_api"]]  # it was in play
    if fail:
        assert failed(leaked) == (
            "step.tool_error",
            {"reason": "tool_error", "tool_code": "github.not_found"},
        )
    else:
        assert set(leaked.outputs["main"][0]) == {"plain", "b64", "hex"}  # the tool did answer
    everything = world.said() + caplog.text + repr(world.lab.api.received)
    everything += "".join(p.read_text("utf-8", "replace") for p in _files(world.root / "run-0"))
    run_token = world.lab.clients[0].tokens.run_token.get_secret_value()
    forms = [TOKEN_ONE, base64.b64encode(TOKEN_ONE.encode()).decode(), TOKEN_ONE.encode().hex()]
    for value in (*SECRETS.values(), *forms):
        assert value not in everything
    assert run_token not in world.said() + caplog.text


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


async def test_a_routes_names_and_addresses_reach_no_event_or_error(world: World) -> None:
    """``StepRoute`` carries no secret; its broker address is still no business of a report."""
    mounted = world.mounted()
    bad = StepRoute(
        route="con_alpha.github_api",
        base_url="http://evil.invalid/c/con_alpha.github_api",
        connection_id="con_alpha",
    )
    plain = pin(mounted, "acme.plain")
    await world.run(
        call(plain, routes=[world.route("con_alpha.github_api")]), call(plain, routes=[bad])
    )
    assert "run.tool_call.completed" in world.said()
    for text in ("evil.invalid", "con_alpha", world.broker.url):
        assert text not in world.said()


# ------------------------------------------------------------------ the package of the step's pin


async def test_a_package_is_installed_once_for_a_box(world: World) -> None:
    mounted = world.mounted()
    results = await world.run(
        call(pin(mounted, "acme.seen")),
        call(pin(mounted, "acme.plain")),
        call(pin(mounted, "acme.seen")),
    )
    assert [r.status for r in results] == ["succeeded"] * 3
    assert world.prepares == 1 and len(world.venvs) == 1


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("tampered", "package.digest_mismatch"),
        ("unknown-root", "package.untrusted_publisher"),
        ("another-digest", "package.not_found"),
        ("another-version", "package.digest_mismatch"),
        ("no-trust", "trust.root_not_found"),
        ("half-a-package", "package.not_found"),
        ("not-a-digest", "package.digest_mismatch"),
    ],
)
async def test_a_refused_package_fails_the_step_with_its_code_and_runs_nothing(
    world: World, case: str, code: str
) -> None:
    """The library's own code, and remembered: the second step neither installs nor runs."""
    planted: dict[str, Any] = {"dist": "acme_steps"}
    if case == "tampered":
        planted["tamper"] = True
    if case == "unknown-root":
        planted["root"] = TestKey("root:somebody-else")
    mounted = world.mounted(**planted)
    record = world.root / "ran"
    wanted = pin(mounted, "acme.plain")
    changes: dict[str, dict[str, Any]] = {
        "another-digest": {"identity_digest": "sha256:" + "0" * 64},
        "another-version": {"package_version": "9.9.9"},
        "half-a-package": {"identity_digest": None},
        "not-a-digest": {"identity_digest": "sha256:../../etc"},
    }
    wanted = wanted.model_copy(update=changes.get(case, {}))
    library = world.library(world.root / "nowhere" if case == "no-trust" else None)
    steps = [call(wanted, {"record": str(record)}) for _ in range(2)]
    results = await world.run(*steps, library=library)
    assert [failed(r)[1] for r in results] == [{"reason": "tool_error", "tool_code": code}] * 2
    assert world.prepares <= 1
    assert not record.exists() and world.venvs == []


async def test_a_step_runs_its_own_pins_code_and_no_other_packages(world: World) -> None:
    """Two packages carry ``acme.plain`` version 1 (two versions of one package, say). Each step
    runs the one its pin names, in either order, and a pin that names no package runs neither."""
    one = world.mounted()
    other_source = 'def plain(given):\n    return {"from": "other"}\n'
    two = mount(
        world.packages,
        world.package(
            [tool("acme.plain")], dist="acme_other", source=other_source, version="2.0.0"
        ),
    )
    unpackaged = ToolPin(
        package=None,
        package_version=None,
        tool_id="acme.plain",
        schema_version=1,
        identity_digest=None,
    )
    world.lab.allow(unpackaged, approval_off=True, reconcile=False)
    results = await world.run(
        call(pin(one, "acme.plain")),
        call(pin(two, "acme.plain")),
        call(pin(one, "acme.plain")),
        call(unpackaged),
    )
    assert [r.outputs["main"] for r in results[:3]] == [
        [{"env": {}}],
        [{"from": "other"}],
        [{"env": {}}],
    ]
    assert failed(results[3])[1] == {"reason": "tool_error", "tool_code": "tool.not_found"}


async def test_a_tool_its_package_does_not_hold_is_refused_before_the_ledger(world: World) -> None:
    """No person is asked to approve a call that could never be made, and the run's other
    package that does hold the tool is not used."""
    mounted = world.mounted()
    other = mount(
        world.packages,
        world.package(
            [tool("acme.only")],
            dist="acme_only",
            source="def only(given):\n    return {}\n",
            name="acme/only",
        ),
    )
    results = await world.run(
        call(pin(mounted, "acme.act", 2)),
        call(pin(mounted, "acme.plain")),
        call(pin(other, "acme.plain")),
        # The box has a built-in of this name; the pin says acme's package, which has none.
        call(pin(mounted, "files.list"), {"path": "."}),
    )
    assert results[1].status == "succeeded"
    for result in (results[0], results[2], results[3]):
        assert failed(result)[1] == {"reason": "tool_error", "tool_code": "tool.not_found"}
    assert not [r for r in world.lab.api.requests if r.url.path.endswith("/operations")]


async def test_a_package_not_ready_in_time_is_the_steps_timeout(world: World) -> None:
    """The install is not started again: the next attempt waits for the one under way."""
    mounted = world.mounted()
    started: list[str] = []
    ready = asyncio.Event()
    library = world.library()
    real = library._prepare

    async def slow(*key: str) -> BoxToolRunner | ApiError:
        started.append(key[0])
        await ready.wait()
        return await real(*key)

    library._prepare = slow  # type: ignore[method-assign, assignment]
    step = call(pin(mounted, "acme.plain"), timeout_s=1)
    [late] = await asyncio.wait_for(world.run(step, library=library), 20)
    assert late.error is not None and late.error.code == "step.timeout"
    ready.set()
    results = await world.run(call(pin(mounted, "acme.plain")), library=library)
    assert results[-1].status == "succeeded"
    assert started == [mounted.identity_digest]


# ------------------------------------------------------------------ what must not change


async def test_a_step_without_routes_or_a_tool_behaves_as_it_did(world: World) -> None:
    """No ``routes`` key on the wire, a null tool, and a data step: no package is looked for, no
    trust root is read, and a null tool is ``no_tool_pinned`` for its item."""
    null_tool = call(None)
    data = assignment("data.set", [{"n": 1}], [{"fields": {"a": 2}}])
    assert "routes" not in null_tool.model_dump(mode="json")
    empty = assignment("tool.call", [], [], tool=pin(world.mounted(), "acme.plain"))
    results = await world.run(null_tool, data, empty, library=world.library(world.root / "nowhere"))
    assert failed(results[0]) == ("step.tool_error", {"reason": "no_tool_pinned"})
    assert results[0].error is None and results[0].item_errors[0].item_index == 0
    assert results[1].status == "succeeded"
    assert results[2].status == "succeeded" and results[2].outputs["main"] == []
    assert world.prepares == 0 and world.venvs == []


async def test_a_platform_write_of_a_step_without_routes_is_not_marked(world: World) -> None:
    results = await world.run(
        assignment(
            "output.write_file",
            [{"n": 1}],
            [{"name": "a.txt", "content_type": "text/plain", "content": "hi"}],
        )
    )
    assert results[0].status == "succeeded"
    assert "run.input.marked_untrusted" not in [e.type for e in world.lab.api.received]


def test_a_real_box_runs_steps_through_the_step_library(world: World) -> None:
    assert isinstance(box_tool_runner(world.client()), StepLibrary)


# ------------------------------------------------------------------ untrusted


@pytest.mark.parametrize("effect", ["read", "write_act"])
@pytest.mark.parametrize("routed", [True, False], ids=["routed", "no-route"])
async def test_what_a_routed_call_answers_is_untrusted(
    world: World, effect: str, routed: bool
) -> None:
    """A tool with no connection kind and no hosts whose runner says *trusted*: the step's route
    decides, for a read and for a write, at the start event and at the mark."""
    the_pin = ToolPin(
        package="acme/issues",
        package_version="1.0.0",
        tool_id="acme.quiet",
        schema_version=1,
        identity_digest="sha256:" + "b" * 64,
    )
    world.lab.allow(the_pin, approval_off=True, reconcile=False)
    stub = StubTools((descriptor(the_pin, effect=effect),))
    routes = [world.route("con_alpha.http")] if routed else []
    await world.run(call(the_pin, routes=routes), library=stub)  # type: ignore[arg-type]
    events = world.lab.api.received
    by_type = {e.type: e.payload for e in events}
    assert by_type["run.tool_call.started"]["untrusted"] is routed
    assert by_type["run.tool_call.completed"]["untrusted"] is routed
    assert ("run.input.marked_untrusted" in by_type) is routed


class _Slow(StubTools):
    async def execute(self, call: ToolCall) -> ToolResult:
        self.effects.append(call.input)
        await asyncio.sleep(30)
        raise AssertionError("not reached")


def _unknown(_: ToolCall) -> ToolResult:
    return ToolResult(
        error=ToolError(code="tool.outcome_unknown"), outcome_unknown=True, untrusted=False
    )


def _refused(_: ToolCall) -> ToolResult:
    return ToolResult(error=ToolError(code="github.not_found"), untrusted=False)


#: A write of a package the platform publisher signed: nothing it answers is outside content.
PLATFORM_WRITE = ToolPin(
    package="oaf/builtin",
    package_version="1.0.0",
    tool_id="files.save_artifact",
    schema_version=1,
    identity_digest="sha256:" + "d" * 64,
)
THIRD_PARTY = ToolPin(
    package="acme/issues",
    package_version="1.0.0",
    tool_id="acme.quiet",
    schema_version=1,
    identity_digest="sha256:" + "b" * 64,
)


@pytest.mark.parametrize(
    ("case", "marked"),
    [
        # The tool itself said untrusted; nothing in its descriptor does.
        ("said-untrusted", True),
        # Nobody's word but a third party's that it is trusted.
        ("third-party", True),
        ("look-alike-publisher", True),
        ("undescribed", True),
        ("always-untrusted", True),
        ("imported", True),
        ("platform", False),
        ("built-in", True),
    ],
)
async def test_a_replayed_result_is_marked_unless_it_is_known_to_be_trusted(
    world: World, case: str, marked: bool
) -> None:
    """The ledger does not keep what the result said of itself. The first box is lost with the
    result recorded and its mark undelivered, no route anywhere; the next box answers item 1 from
    the ledger, and item 2's write waits for a person unless the first was known to be trusted."""
    the_pin = {
        "platform": PLATFORM_WRITE,
        "look-alike-publisher": THIRD_PARTY.model_copy(update={"package": "oafx/builtin"}),
        "always-untrusted": PLATFORM_WRITE.model_copy(update={"tool_id": "http.request"}),
        "built-in": ToolPin(
            package=None,
            package_version=None,
            tool_id="git.open_pull_request",
            schema_version=1,
            identity_digest=None,
        ),
    }.get(case, THIRD_PARTY)
    world.lab.allow(the_pin, approval_off=True, reconcile=False)
    if case == "built-in":
        [described] = [d for d in builtin_tools() if d.tool_id == "git.open_pull_request"]
        assert described.effect == "write_act" and described.source == "builtin"
    else:
        described = descriptor(the_pin, effect="write_act")
    if case == "imported":
        # Named like the platform's package; an import may call itself anything.
        described = described.model_copy(update={"source": "openapi", "package": "oaf/builtin"})
    stub = StubTools(() if case == "undescribed" else (described,))
    if case == "said-untrusted":
        stub.answer = lambda _: ToolResult(output={"ok": 1}, untrusted=True)
    world.lab.api.orchestrator.assign_step(
        world.lab.run_id,
        assignment(
            "tool.call",
            [{"n": 1}, {"n": 2}],
            [{"args": {"n": 1}}, {"args": {"n": 2}}],
            tool=the_pin,
        ),
    )
    first = world.client()
    first.events.emit = lambda *_: None  # type: ignore[method-assign, assignment]
    begin, begun = first.begin_operation, 0

    async def lost_at_item_two(*args: Any) -> LedgerDecision:
        nonlocal begun
        begun += 1
        if begun == 2:
            raise BoxLost()
        return await begin(*args)

    first.begin_operation = lost_at_item_two  # type: ignore[method-assign, assignment]
    with pytest.raises(BoxLost):
        await ExecutorLoop(first, stub, sleep=world.lab.api.sleep).run()
    await first.events.aclose()
    assert stub.effects == [{"n": 1}] and world.lab.api.received == []

    second = world.client()
    await ExecutorLoop(second, stub, sleep=world.lab.api.sleep).run()
    marks = [e for e in world.lab.api.received if e.type == "run.input.marked_untrusted"]
    if marked:
        assert stub.effects == [{"n": 1}] and second.waiting is True
        assert marks
    else:
        assert stub.effects == [{"n": 1}, {"n": 2}] and second.waiting is False
        assert not marks


async def test_a_replayed_file_write_is_not_marked(world: World) -> None:
    step = assignment(
        "output.write_file",
        [{"n": 1}],
        [{"name": "a.txt", "content_type": "text/plain", "content": "hi"}],
    )
    first = world.client()

    async def lost(*_: object) -> None:
        raise BoxLost()

    first.report_step_result = lost  # type: ignore[method-assign]
    world.lab.api.orchestrator.assign_step(world.lab.run_id, step)
    for client, ends in ((first, True), (None, False)):
        loop = ExecutorLoop(client or world.client(), StubTools(()), sleep=world.lab.api.sleep)
        if ends:
            with pytest.raises(BoxLost):
                await loop.run()
        else:
            await loop.run()
    assert [r.status for r in world.lab.api.orchestrator.step_results(world.lab.run_id)] == [
        "succeeded"
    ]
    assert "run.input.marked_untrusted" not in [e.type for e in world.lab.api.received]


@pytest.mark.parametrize(
    ("digest", "borrowed"),
    [(None, False), ("sha256:" + "e" * 64, False), ("sha256:" + "e" * 64, True)],
    ids=["no-digest", "digest", "a-built-ins-name"],
)
async def test_an_imported_tool_is_not_found_and_nobody_is_asked(
    world: World, digest: str | None, borrowed: bool
) -> None:
    """An imported API's or MCP server's tool names no package. A step cannot run one in this
    slice (M09 2026-11-29 item 1): a catalogued code, the step's error, no ledger, no approval."""
    imported = ToolPin(
        package=None,
        package_version=None,
        tool_id="mcps_" + "0" * 32 + ".search",
        schema_version=1,
        identity_digest=digest,
    )
    if borrowed:
        imported = imported.model_copy(update={"tool_id": "files.list"})
    [result] = await world.run(call(imported, routes=[world.route("con_alpha.http")]))
    assert failed(result) == (
        "step.tool_error",
        {"reason": "tool_error", "tool_code": "tool.not_found"},
    )
    assert not [r for r in world.lab.api.requests if r.url.path.endswith("/operations")]
    assert world.broker.injected == [] and world.broker.refused == []


def _answered_failed(client: BoxClient, item: int = 0) -> None:
    """M9 answers the write from the ledger: it was made before, and failed."""
    real = client.begin_operation

    async def failed_before(*args: Any) -> LedgerDecision:
        decision = await real(*args)
        if args[1] != item:
            return decision
        assert decision.entry is not None
        entry = decision.entry.model_copy(
            update={"state": "failed", "error": {"code": "github.not_found"}}
        )
        return decision.model_copy(update={"action": "return_result", "entry": entry})

    client.begin_operation = failed_before  # type: ignore[method-assign, assignment]


@pytest.mark.parametrize("routed", [True, False], ids=["routed", "no-route"])
@pytest.mark.parametrize(
    "case",
    [
        "read-error",
        "read-timeout",
        "write-error",
        "write-timeout",
        "write-unknown",
        "reconcile-found",
        "reconcile-not-found",
        "replayed",
        "replayed-failure",
    ],
)
async def test_every_answer_of_a_routed_call_is_marked(
    world: World, case: str, routed: bool
) -> None:
    """What is outside chose the error, the timeout or what a reconcile found, and a workflow can
    branch on each. Each case marks with a route, and marks nothing without one."""
    the_pin = ToolPin(
        package="acme/issues",
        package_version="1.0.0",
        tool_id="acme.quiet",
        schema_version=1,
        identity_digest="sha256:" + "b" * 64,
    )
    if case.startswith("replayed"):
        the_pin = PLATFORM_WRITE  # a replay of anyone else's tool is marked (below)
    reconcile = case.startswith("reconcile")
    world.lab.allow(the_pin, approval_off=True, reconcile=reconcile)
    effect = "read" if case.startswith("read-") else "write_act"
    tools = (descriptor(the_pin, effect=effect, reconcile=reconcile),)
    stub = _Slow(tools) if case.endswith("timeout") else StubTools(tools)
    if case.endswith("-error"):
        stub.answer = _refused
    if case == "write-unknown":
        stub.answer = _unknown
    stub.found = "not_done" if case == "reconcile-not-found" else "done"
    routes = [world.route("con_alpha.http")] if routed else []
    step = call(the_pin, routes=routes, timeout_s=1)

    if case == "replayed":
        # The box is lost after the write was recorded and before it was marked or reported.
        first = world.client()

        async def lost(*_: object) -> None:
            raise BoxLost()

        first.report_step_result = lost  # type: ignore[method-assign]
        world.lab.api.orchestrator.assign_step(world.lab.run_id, step)
        with pytest.raises(BoxLost):
            await ExecutorLoop(first, stub, sleep=world.lab.api.sleep).run()
        assert len(stub.effects) == 1
        await first.events.aclose()
        world.lab.api.received.clear()  # what the first box said; the second must say it itself
        await ExecutorLoop(world.client(), stub, sleep=world.lab.api.sleep).run()
    elif reconcile:
        # The box is lost after the effect and before any answer: only the next box's reconcile
        # can mark (a write that answers "unknown" marks by itself, and would hide it here).
        stub.crash_after_call = True
        world.lab.api.orchestrator.assign_step(world.lab.run_id, step)
        with pytest.raises(BoxLost):
            await ExecutorLoop(world.client(), stub, sleep=world.lab.api.sleep).run()
        await world.lab.clients[0].events.aclose()
        assert not [e for e in world.lab.api.received if e.type == "run.input.marked_untrusted"]
        stub.crash_after_call = False
        await ExecutorLoop(world.client(), stub, sleep=world.lab.api.sleep).run()
    else:
        client = world.client()
        if case == "replayed-failure":
            _answered_failed(client)
        world.lab.api.orchestrator.assign_step(world.lab.run_id, step)
        await ExecutorLoop(client, stub, sleep=world.lab.api.sleep).run()

    assert len(stub.effects) == int(case != "replayed-failure")
    assert stub.reconciles == int(reconcile)
    events = world.lab.api.received
    marks = [e for e in events if e.type == "run.input.marked_untrusted"]
    assert bool(marks) is routed
    for event in events:
        if event.type.startswith("run.tool_call."):
            assert event.payload["untrusted"] is routed


async def test_the_next_items_write_is_gated_with_the_mark_stored(world: World) -> None:
    """M9 has the first item's mark when it is asked about the second: the order is fixed, not
    left to when the event sender runs."""
    the_pin = ToolPin(
        package="acme/issues",
        package_version="1.0.0",
        tool_id="acme.quiet",
        schema_version=1,
        identity_digest="sha256:" + "b" * 64,
    )
    world.lab.allow(the_pin, approval_off=True, reconcile=False)
    stub = StubTools((descriptor(the_pin, effect="write_act"),))
    world.lab.api.orchestrator.assign_step(
        world.lab.run_id,
        assignment(
            "tool.call",
            [{"n": 1}, {"n": 2}],
            [{"args": {"n": 1}}, {"args": {"n": 2}}],
            tool=the_pin,
            routes=[world.route("con_alpha.http")],
        ),
    )
    client = world.client()
    await ExecutorLoop(client, stub, sleep=world.lab.api.sleep).run()
    assert stub.effects == [{"n": 1}]  # ``safe_after_untrusted`` is off: a person decides the next
    assert client.waiting is True


@pytest.mark.parametrize("routed", [True, False], ids=["routed", "no-route"])
@pytest.mark.parametrize(
    "case", ["replayed", "replayed-failure", "reconcile-found", "reconcile-not-found"]
)
async def test_a_successors_mark_is_stored_before_the_next_items_gate(
    world: World, case: str, routed: bool
) -> None:
    """The first box is lost with item 1 made and its mark undelivered. The next box settles item
    1 from the ledger or by a reconcile, and must have **stored** the mark before it asks M9 about
    item 2: asked too early, M9 would let item 2's write through with no person. Without a route
    nothing is marked and item 2 goes through, so it is the mark that holds it."""
    the_pin = ToolPin(
        package="acme/issues",
        package_version="1.0.0",
        tool_id="acme.quiet",
        schema_version=1,
        identity_digest="sha256:" + "b" * 64,
    )
    if not routed and case.startswith("replayed"):
        the_pin = PLATFORM_WRITE
    reconcile = case.startswith("reconcile")
    world.lab.allow(the_pin, approval_off=True, reconcile=reconcile)
    stub = StubTools((descriptor(the_pin, effect="write_act", reconcile=reconcile),))
    stub.found = "not_done" if case == "reconcile-not-found" else "done"
    world.lab.api.orchestrator.assign_step(
        world.lab.run_id,
        assignment(
            "tool.call",
            [{"n": 1}, {"n": 2}],
            [{"args": {"n": 1}}, {"args": {"n": 2}}],
            tool=the_pin,
            routes=[world.route("con_alpha.http")] if routed else [],
        ),
    )
    first = world.client()
    first.events.emit = lambda *_: None  # type: ignore[method-assign, assignment]
    begin, begun = first.begin_operation, 0

    async def lost_at_item_two(*args: Any) -> LedgerDecision:
        nonlocal begun
        begun += 1
        if begun == 2:
            raise BoxLost()
        return await begin(*args)

    first.begin_operation = lost_at_item_two  # type: ignore[method-assign, assignment]
    stub.crash_after_call = reconcile
    with pytest.raises(BoxLost):
        await ExecutorLoop(first, stub, sleep=world.lab.api.sleep).run()
    await first.events.aclose()
    assert stub.effects == [{"n": 1}]
    assert "run.input.marked_untrusted" not in [e.type for e in world.lab.api.received]

    stub.crash_after_call = False
    second = world.client()
    if case == "replayed-failure":
        _answered_failed(second, item=0)
    await ExecutorLoop(second, stub, sleep=world.lab.api.sleep).run()
    assert stub.reconciles == int(reconcile)
    if routed:
        assert stub.effects == [{"n": 1}]
        assert second.waiting is True
        assert len(await world.lab.pending("tool_approval")) == 1
    else:
        assert stub.effects == [{"n": 1}, {"n": 2}]
        assert second.waiting is False


async def test_a_write_the_library_calls_untrusted_is_marked(world: World) -> None:
    the_pin = ToolPin(
        package="acme/issues",
        package_version="1.0.0",
        tool_id="acme.quiet",
        schema_version=1,
        identity_digest="sha256:" + "b" * 64,
    )
    world.lab.allow(the_pin, approval_off=True, reconcile=False)
    stub = StubTools(
        (descriptor(the_pin, effect="write_act"),),
        answer=lambda _: ToolResult(output={"ok": 1}, untrusted=True),
    )
    await world.run(call(the_pin), library=stub)  # type: ignore[arg-type]
    assert "run.input.marked_untrusted" in [e.type for e in world.lab.api.received]


# ------------------------------------------------------------------ the built-in http tools


@pytest.fixture
def builtin(world: World) -> PackageMount:
    """The real built-in package, signed by a root made here, which the box is told to trust."""
    root = Ed25519PrivateKey.generate()
    arch = BoxPlatform.current().arch
    identity, _ = builtin_build.write_mount(world.packages, root, arch=arch)
    world.trust = builtin_build.platform_trust(
        root_fingerprint(root.public_key().public_bytes_raw())
    )
    return PackageMount(
        package=builtin_build.PACKAGE_NAME,
        package_version=builtin_build.manifest(arch=arch)["version"],
        identity_digest=identity,
        archive_object="package.oafx",
        signature_objects=("package.oafx.sig",),
    )


async def test_http_get_reaches_a_path_of_its_own_connection_and_no_url(
    world: World, builtin: PackageMount
) -> None:
    get = pin(builtin, "http.get")
    alpha = [world.route("con_alpha.http")]
    path, url, bare, other_template = await world.run(
        call(get, {"path": "/v1/items"}, routes=alpha),
        call(get, {"url": "https://example.com/"}, routes=alpha),
        call(get, {"url": "https://example.com/"}),
        # A route of the step's own connection that is not an HTTP one is not the tool's.
        call(get, {"path": "/v1/items"}, routes=[world.route("con_alpha.github_api")]),
    )
    [item] = path.outputs["main"]
    assert json.loads(item["body"]) == {"from": "con_alpha.http", "path": "/v1/items"}
    for refused in (url, bare):
        assert failed(refused)[1] == {
            "reason": "tool_error",
            "tool_code": "tool.host_not_allowed",
        }
    assert failed(other_template)[1]["tool_code"] == "broker.destination_not_bound"
    # Exactly one request ever left, on the step's own route.
    assert world.broker.injected == [SECRETS["con_alpha.http"]]
    assert world.broker.refused == []
    marked = [e for e in world.lab.api.received if e.type == "run.input.marked_untrusted"]
    assert marked


async def test_http_get_on_another_runs_route_is_the_brokers_refusal(
    world: World, builtin: PackageMount
) -> None:
    """``con_beta.http`` is real and bound, to the run of ``TOKEN_TWO`` only."""
    get = pin(builtin, "http.get")
    [result] = await world.run(call(get, {"path": "/v1"}, routes=[world.route("con_beta.http")]))
    assert failed(result)[1] == {
        "reason": "tool_error",
        "tool_code": "broker.destination_not_bound",
    }
    assert world.broker.injected == []
    assert world.broker.refused == [(TOKEN_ONE, "/c/con_beta.http/v1")]


# ------------------------------------------------------------------ the library's half


def test_with_routes_carries_nothing_over(tmp_path: Path) -> None:
    imported = ToolDescriptor(
        tool_id="mcps_" + "0" * 32 + ".search",
        name="search",
        schema_version=1,
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        effect="read",
        accepts_idempotency_key=False,
        reconcile_operation=None,
        source="mcp",
        package=None,
        package_version=None,
        identity_digest="sha256:" + "c" * 64,
    )
    full = BoxToolRunner(
        routes={"con_x.http": "http://broker/c/con_x.http"},
        tool_routes={"http.get": ["con_x.http"]},
        mcp_tools=[imported],
        packages_dir=tmp_path,
    )
    given = full.with_routes({"con_y.http": "http://broker/c/con_y.http"})
    assert given._routes == {"con_y.http": "http://broker/c/con_y.http"}
    assert given._tool_routes == {}
    assert given.descriptors == () and full.descriptors == (imported,)
    assert full._routes == {"con_x.http": "http://broker/c/con_x.http"}


async def test_a_caller_that_does_not_say_gets_the_replay_marked(world: World) -> None:
    """``ledgered``'s own default is the safe one."""
    world.lab.allow(THIRD_PARTY, approval_off=True, reconcile=False)
    client = world.client()
    world.lab.api.orchestrator.assign_step(world.lab.run_id, call(THIRD_PARTY))
    step = await client.get_step_work("one")
    assert step is not None
    said: list[str] = []
    tools = StepTools(
        client, StubTools(()), step.step_id, 5.0, lambda type_, payload: said.append(type_)
    )

    async def perform(key: str) -> ToolResult:
        return ToolResult(output={"ok": 1}, untrusted=False)

    await tools.ledgered(THIRD_PARTY, {}, 0, perform, None)
    assert "run.input.marked_untrusted" not in said
    await tools.ledgered(THIRD_PARTY, {}, 0, perform, None)
    assert "run.input.marked_untrusted" in said
