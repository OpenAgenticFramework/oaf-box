# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``memory.read`` and ``memory.save``: text a workflow or an agent keeps between its runs (#22).

Both use the run's own credential, so the library runs them in the box agent's process, as it runs
``files.save_artifact`` (``files.py`` says why). These entry points exist only so the manifest
names them, and refuse if they are ever started as package code.
"""

from typing import Any

from ._route import Failure


def read(given: dict[str, Any]) -> dict[str, Any]:
    raise Failure("platform.unavailable", "memory.read runs in the box agent's process only")


def save(given: dict[str, Any]) -> dict[str, Any]:
    raise Failure("platform.unavailable", "memory.save runs in the box agent's process only")
