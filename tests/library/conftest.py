# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The library tests' lab: a packages directory, a venv root and the golden package."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m05_tools import PackageMount, TrustRoot
from oaf_kernel.testing.m05_packages import default_trust
from pydantic import SecretStr

from oaf_box.library import BoxToolRunner
from tests.leases import proxy
from tests.library.packages import Built, build, golden_wheel, manifest, mount, tool

#: A planted broker token: never a credential.
BROKER_TOKEN = "oaf-broker-planted-0123456789abcdef"

_TEXT = {"type": "object", "properties": {"text": {"type": "string"}}}
_STRICT_TEXT = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}

#: The golden package's tools, each with what its manifest says of it.
GOLDEN = (
    tool("acme.echo", input_schema=_TEXT | {"additionalProperties": True}, output_schema=_TEXT),
    tool("acme.keyed", effect="write_act", accepts_idempotency_key=True, output_schema=_TEXT),
    tool("acme.fail"),
    tool("acme.boom", connection_kind="github_token"),
    tool("acme.bad_output", output_schema=_STRICT_TEXT),
    tool("acme.env", hosts=("api.example.com",)),
    tool("acme.env_conn", connection_kind="github_token"),
    tool("acme.chatty"),
    tool("acme.huge"),
    tool("acme.sleepy"),
    tool("acme.spawner"),
    tool("acme.leaver"),
    tool(
        "acme.send",
        effect="write_act",
        accepts_idempotency_key=True,
        reconcile_operation="acme.find_sent",
        output_schema={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    ),
    tool("acme.find_sent", accepts_idempotency_key=True),
    # A plain write tool whose reconcile checker reaches outside (hosts).
    tool("acme.send_quiet", reconcile_operation="acme.find_sent_outside", effect="write_act"),
    tool("acme.find_sent_outside", hosts=("api.example.com",)),
)
ENTRY_POINTS = {t["name"]: f"acme_tools:{t['name'].split('.', 1)[1]}" for t in GOLDEN}


@dataclass
class Lab:
    root: Path
    packages_dir: Path
    venv_root: Path
    trust: TrustRoot

    def build(
        self,
        tools: Iterable[Mapping[str, Any]] = GOLDEN,
        entry_points: Mapping[str, str] | None = None,
        *,
        wheels: Iterable[tuple[str, bytes]] | None = None,
        tamper: bool = False,
        **manifest_fields: Any,
    ) -> Built:
        listed = list(tools)
        points = entry_points if entry_points is not None else ENTRY_POINTS
        house = list(wheels) if wheels is not None else [golden_wheel(points)]
        work = self.root / f"build-{len(list(self.root.glob('build-*')))}"
        work.mkdir()
        return build(work, manifest(listed, **manifest_fields), house, tamper=tamper)

    def mount(self, built: Built, **kwargs: Any) -> PackageMount:
        return mount(self.packages_dir, built, **kwargs)

    def runner(self, **kwargs: Any) -> BoxToolRunner:
        settings: dict[str, Any] = {
            "packages_dir": self.packages_dir,
            "venv_root": self.venv_root,
            "broker_token": SecretStr(BROKER_TOKEN),
            "broker_access": proxy(),
        }
        settings.update(kwargs)
        return BoxToolRunner(**settings)

    async def prepared(self, **kwargs: Any) -> BoxToolRunner:
        """A runner with the golden package prepared."""
        runner = self.runner(**kwargs)
        await runner.prepare_box([self.mount(self.build())], self.trust)
        return runner


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    packages = tmp_path / "packages"
    packages.mkdir()
    return Lab(tmp_path, packages, tmp_path / "venvs", default_trust())
