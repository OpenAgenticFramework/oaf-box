# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A real code runner on a temporary scratch volume, served in a thread of the test process, and
the executor's channel to it. In tests both sides are the same user, so the channel is told to
expect that user as the code user; the image tests check the two fixed users.

The per-box channel secret is planted as two files, as M10 writes one into each container: the
runner's copy (which it removes once read) and the executor's."""

import os
import secrets
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from oaf_box.coderunner.server import serve
from oaf_box.executor.channel import CodeChannel
from tests.executor.conftest import Lab, lab  # noqa: F401 - the lab fixture, shared

__all__ = ["Runner", "lab", "plant_secret"]


def plant_secret(directory: Path, name: str, secret: bytes) -> Path:
    path = directory / name
    path.write_bytes(secret)
    path.chmod(0o400)
    return path


class Runner:
    def __init__(self, scratch: Path, executor_secret: Path, runner_secret: Path) -> None:
        self.scratch = scratch
        self.executor_secret = executor_secret
        self.runner_secret = runner_secret

    def channel(self, client: object) -> CodeChannel:
        return CodeChannel(
            client,  # type: ignore[arg-type]
            scratch=self.scratch,
            code_uid=os.getuid(),
            connect_deadline_s=5.0,
            secret_file=self.executor_secret,
        )


@pytest.fixture
def runner(tmp_path: Path) -> Iterator[Runner]:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    secret = secrets.token_hex(32).encode()
    executor_secret = plant_secret(tmp_path, "executor_secret", secret)
    runner_secret = plant_secret(tmp_path, "runner_secret", secret)
    thread = threading.Thread(
        target=serve, args=(scratch,), kwargs={"secret_file": runner_secret}, daemon=True
    )
    thread.start()
    yield Runner(scratch, executor_secret, runner_secret)
