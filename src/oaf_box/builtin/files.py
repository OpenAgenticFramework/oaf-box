# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``files.save_artifact``: store a workspace file as one of the run's files (M18).
``files.read_text``: the text of one of the run's files, such as an uploaded PDF (oaf-box#16).

The upload is made with the run's own credential, which lives in the box agent's process (read
from its tmpfs file, never an environment variable) and is never handed to a child process. So
the library runs this tool **in the agent's process** (``oaf_box.library.runner``, through the
``ArtifactStore`` it was given), the way the assistant's tools run; this package declares the tool
(its schemas and identity are signed with the rest) and this entry point exists only so the
manifest names one. If it is ever started as package code it refuses, because a child process
holds no credential that could upload anything.

``files.read_text`` downloads with the same credential, so it runs in the agent's process too.

``files.read``, ``files.write`` and ``files.list`` are the slice's static built-ins
(``oaf_box.tools.files``) and are not declared again here.
"""

from typing import Any

from ._route import Failure


def save_artifact(given: dict[str, Any]) -> dict[str, Any]:
    raise Failure(
        "platform.unavailable", "files.save_artifact runs in the box agent's process only"
    )


def read_text(given: dict[str, Any]) -> dict[str, Any]:
    raise Failure("platform.unavailable", "files.read_text runs in the box agent's process only")
