# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""What the tests stand up: the kernel's fake forge behind the kernel's fake broker, on a socket.

``Forge`` is the whole outside of a box for ``git.open_pull_request`` and the two ``github.*``
tools:

* ``FakeGitHub`` (``oaf_kernel.testing.fake_github``) holds ``acme/demo`` and accepts only the
  planted ``github_token`` value ``TOKEN``;
* ``FakeBroker`` (``oaf_kernel.fakes.m10_broker``) holds that token in ``FakeVault`` as the
  connection's secret, with the connection's two routes built from the kernel's one expansion of the
  ``github_token`` templates (``route_specs_for``): the exact allowlists, ``Bearer`` on
  ``github_api`` and ``basic_x_access_token`` on ``github_git``, and the push check on
  ``run_branch(run_id)``;
* a local HTTP server puts the broker on a socket, because a real ``git`` client needs one.

The box side gets only what a box gets: the broker's base URLs and a broker token. ``TOKEN`` never
leaves the forge, which is what ``test_no_token_in_git_config_or_env`` checks.

Every token and secret here is planted; none is a credential.
"""

import asyncio
import os
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from oaf_kernel.context import Actor, TenantContext
from oaf_kernel.contracts.m01_identity import BrokerBinding
from oaf_kernel.contracts.m03_vault import SecretValue
from oaf_kernel.contracts.m05_tools import GITHUB_TOKEN, ConnectionInfo, RouteAuth, route_specs_for
from oaf_kernel.contracts.m07_engines import run_branch
from oaf_kernel.contracts.m10_runner import RouteBinding
from oaf_kernel.fakes.m01_identity import FakeIdentity
from oaf_kernel.fakes.m03_vault import FakeVault
from oaf_kernel.fakes.m10_broker import (
    BrokerRequest,
    BrokerRoute,
    FakeBroker,
    UpstreamRequest,
    UpstreamResponse,
)
from oaf_kernel.ids import new_id
from oaf_kernel.testing.fake_github import FakeGitHub
from oaf_kernel.testing.m05_tools import REPOSITORY, TOKEN
from pydantic import SecretStr

from oaf_box.tools import BuiltinToolRunner, GitBinding
from tests.leases import proxy

CONNECTION_ID = "con_planted_github"
BOX_ADDRESS = "172.30.0.2"
# What api.github.com resolved to, for the broker's address check: globally routable on purpose.
GITHUB_ADDRESS = "140.82.112.6"
BASE_REF = "main"
PULLS_PATH = f"/repos/{REPOSITORY}/pulls"
RECEIVE_PACK = f"/{REPOSITORY}.git/git-receive-pack"

__all__ = [
    "BASE_REF",
    "PULLS_PATH",
    "RECEIVE_PACK",
    "REPOSITORY",
    "TOKEN",
    "Forge",
    "forge",
    "git",
]


def git(cwd: Path, *args: str) -> str:
    """A local git command for test set-up and checks (never reaches the broker)."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "LC_ALL": "C",
        "GIT_AUTHOR_NAME": "Someone Else",
        "GIT_AUTHOR_EMAIL": "else@example.test",
        "GIT_COMMITTER_NAME": "Someone Else",
        "GIT_COMMITTER_EMAIL": "else@example.test",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


class _Loop:
    """An event loop in its own thread: the fake broker is async, the HTTP server is threaded."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro: Any, timeout: float = 120.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()


@dataclass
class Forge:
    """One run's outside world, and the runner a box would build for it."""

    github: FakeGitHub
    broker: FakeBroker
    url: str
    run_id: str
    broker_token: SecretStr
    checkout: Path
    #: Called with each request just before the broker forwards it to the forge.
    before_upstream: list[Callable[[UpstreamRequest], None]] = field(default_factory=list)
    #: Every request the broker forwarded, as ``(method, path and query)``, in order.
    upstream: list[tuple[str, str]] = field(default_factory=list)

    @property
    def branch(self) -> str:
        return run_branch(self.run_id)

    @property
    def git_base_url(self) -> str:
        return f"{self.url}/c/{CONNECTION_ID}.github_git"

    @property
    def api_base_url(self) -> str:
        return f"{self.url}/c/{CONNECTION_ID}.github_api"

    @property
    def remote(self) -> str:
        return f"{self.git_base_url}/{REPOSITORY}.git"

    def binding(self) -> GitBinding:
        return GitBinding(
            repository=REPOSITORY,
            base_ref=BASE_REF,
            branch=self.branch,
            api_base_url=self.api_base_url,
            git_base_url=self.git_base_url,
            author_name="Planted Bot",
            author_email="bot@example.test",
            run_id=self.run_id,
        )

    def runner(self) -> BuiltinToolRunner:
        return BuiltinToolRunner(
            checkout=self.checkout,
            git=self.binding(),
            broker_token=self.broker_token,
            broker_access=proxy(),
        )

    def clone(self) -> None:
        """What the harness does before the first turn (M07 *The checkout*): a depth-50 clone of
        ``base_ref`` through the broker, then the run's branch. The broker token goes on the
        command for its length only, as the runner does."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.checkout.parent),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Bearer {self.broker_token.get_secret_value()}",
        }
        argv = ["git", "clone", "--quiet", "--depth", "50", "--branch", BASE_REF]
        done = subprocess.run(
            [*argv, self.remote, str(self.checkout)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0:
            raise AssertionError(f"clone through the broker failed: {done.stderr.strip()}")
        git(self.checkout, "checkout", "--quiet", "-b", self.branch)

    def pulls(self) -> list[dict[str, Any]]:
        return self.github.pull_requests(REPOSITORY)

    def remote_branches(self) -> dict[str, str]:
        return self.github.branches(REPOSITORY)

    def receive_packs(self) -> int:
        """Pack uploads (``POST …/git-receive-pack``) the forge received."""
        return sum(1 for method, path in self.github.requests if path == RECEIVE_PACK)

    def push_attempts(self) -> int:
        """Pushes started: every ``git push`` opens with the receive-pack advertisement, even one
        that then finds nothing to send."""
        return sum(1 for _, target in self.upstream if target.endswith("service=git-receive-pack"))


async def _broker_for(
    github: FakeGitHub,
    forge_hooks: list[Callable[[UpstreamRequest], None]],
    route_auth: RouteAuth | None = None,
):
    identity = FakeIdentity()
    vault = FakeVault(clock=identity.now)
    await vault.create_initial_master_key()
    broker = FakeBroker(identity, vault)
    tenant_id = new_id("ten")
    await vault.create_tenant_key_for(
        None, vault.plant_lifecycle_row(op="create", tenant=tenant_id, by="setup")
    )
    admin = TenantContext(
        tenant_id=tenant_id,
        actor=Actor(kind="user", id=new_id("usr")),
        credential="session",
        credential_hash=SecretStr("planted-hash-admin"),
        source="ui",
        request_id=new_id("req"),
    )
    run_id = new_id("run")
    _, run = identity.issue("run", tenant_id, run_id, timedelta(minutes=30))
    assert run is not None
    secret = await vault.create_secret(
        admin, f"github-{run_id}", SecretValue(kind="key_value", fields={"token": TOKEN})
    )
    vault.bind(run_id, CONNECTION_ID, secret.id)

    async def upstream(request: UpstreamRequest) -> UpstreamResponse:
        for hook in forge_hooks:
            hook(request)
        answer = await asyncio.to_thread(
            github.handle, request.method, request.path, dict(request.headers), request.body
        )
        return UpstreamResponse(answer.status, answer.headers, answer.body)

    info = ConnectionInfo(
        connection_id=CONNECTION_ID,
        name="planted",
        kind="github_token",
        status="ok",
        repository=REPOSITORY,
        secret_id=secret.id,
    )
    bindings = []
    for spec in route_specs_for(info, GITHUB_TOKEN):
        upstream_route = spec.upstream_route()
        broker.add_route(
            BrokerRoute(
                spec.route,
                upstream,
                connection_id=CONNECTION_ID,
                auth=route_auth or spec.auth,
                inject_header=spec.inject_header,
                inject_format=f"{spec.inject_scheme} {{}}" if spec.inject_scheme else "{}",
                secret_field=spec.secret_field,
                addresses=(GITHUB_ADDRESS,),
                allowed=upstream_route.allowed,
                inject_encoding=spec.inject_encoding,
            )
        )
        bindings.append(RouteBinding(route=spec.route, connection_id=CONNECTION_ID))
    broker.open_run(run, bindings)
    token = await broker.issue_broker_token(run, run_id)
    await broker.bind_broker_token(run, run_id, BrokerBinding(box_address=BOX_ADDRESS))
    return broker, run_id, token


def _handler(broker: FakeBroker, loop: _Loop) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _any(self) -> None:
            request = BrokerRequest(
                method=self.command,
                target=self.path,
                source=BrokerBinding(box_address=BOX_ADDRESS),
                headers=list(self.headers.items()),
                body=self._body(),
            )
            response = loop.run(broker.handle(request))
            self.send_response(response.status)
            for name, value in response.headers:
                if name.lower() not in ("content-length", "transfer-encoding", "connection"):
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(response.body)))
            self.end_headers()
            self.wfile.write(response.body)

        def _body(self) -> bytes:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                chunks: list[bytes] = []
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                    if size == 0:
                        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                            pass
                        return b"".join(chunks)
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _any

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


@contextmanager
def forge(
    tmp_path: Path, *, clone: bool = True, route_auth: RouteAuth | None = None
) -> Iterator[Forge]:
    """A forge with ``acme/demo``, its broker on a local port, and (by default) the run's checkout
    at ``tmp_path / "repo"`` on the run's branch. ``route_auth`` overrides the ``auth`` M05 names
    for the connection's routes (``api_key`` for ``github_token``), so a test can hold them as
    ``oauth`` routes (oaf-runner#5)."""
    github = FakeGitHub(root=tmp_path / "forge")
    github.add_repository(REPOSITORY, files={"README.md": "# demo\n", "src/app.py": "print(1)\n"})
    github.add_token(TOKEN, [REPOSITORY])
    loop = _Loop()
    hooks: list[Callable[[UpstreamRequest], None]] = []
    seen: list[tuple[str, str]] = []
    hooks.append(lambda request: seen.append((request.method, request.path)))
    broker, run_id, token = loop.run(_broker_for(github, hooks, route_auth))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(broker, loop))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        made = Forge(
            github=github,
            broker=broker,
            url=f"http://127.0.0.1:{server.server_address[1]}",
            run_id=run_id,
            broker_token=token,
            checkout=tmp_path / "repo",
            before_upstream=hooks,
            upstream=seen,
        )
        if clone:
            made.clone()
        yield made
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        loop.close()
