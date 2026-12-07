# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The box image's entry point: verify the built-ins, then become the box agent; else refuse."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from oaf_box.builtin import build
from oaf_box.builtin.entry import EXIT_REFUSED
from tests.builtin.conftest import fingerprint

REPO = Path(__file__).resolve().parents[2]
AGENT = [sys.executable, "-c", "import os; print('agent answered', os.getpid())"]


def _start(directory: Path, root_fp: str | None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OAF_")}
    env["OAF_BUILTIN_DIR"] = str(directory)
    if root_fp is not None:
        env["OAF_PLATFORM_ROOT_FINGERPRINT"] = root_fp
    return subprocess.run(
        [sys.executable, "-m", "oaf_box.builtin.entry", *AGENT],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.fixture(scope="module")
def signed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Ed25519PrivateKey]:
    root = Ed25519PrivateKey.generate()
    directory = tmp_path_factory.mktemp("builtin")
    build.write_mount(directory, root)
    return directory, root


def test_verified_built_ins_exec_the_agent_in_place(
    signed: tuple[Path, Ed25519PrivateKey],
) -> None:
    directory, root = signed
    started = _start(directory, fingerprint(root))
    assert started.returncode == 0, started.stderr
    assert started.stdout.startswith("agent answered")


@pytest.mark.parametrize("case", ["another root", "no root", "malformed root", "no package"])
def test_the_box_refuses_to_start_unless_the_built_ins_verify(
    signed: tuple[Path, Ed25519PrivateKey], tmp_path: Path, case: str
) -> None:
    directory, _ = signed
    root_fp: str | None = {
        "another root": fingerprint(Ed25519PrivateKey.generate()),
        "no root": None,
        "malformed root": "sha256:nothex",
        "no package": fingerprint(signed[1]),
    }[case]
    started = _start(tmp_path if case == "no package" else directory, root_fp)
    assert started.returncode == EXIT_REFUSED, (case, started.stderr)
    assert "agent answered" not in started.stdout
    assert started.stderr.startswith("oaf-box: refusing to start")


def test_the_image_verifies_in_its_entry_point_and_runs_the_agent_by_default() -> None:
    dockerfile = (REPO / "images" / "box" / "Dockerfile").read_text()
    runtime = dockerfile.split(" AS runtime", 1)[1]
    assert re.search(r'^ENTRYPOINT \["oaf-box-entry"\]$', runtime, re.M)
    assert re.search(r'^CMD \["oaf-box-diagnostic"\]$', runtime, re.M)
    scripts = (REPO / "pyproject.toml").read_text()
    assert 'oaf-box-entry = "oaf_box.builtin.entry:main"' in scripts
    assert 'oaf-box-diagnostic = "oaf_box.diagnostic.runner:main"' in scripts
