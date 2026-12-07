# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The code runner (P4-4c; ADR 0004): ``oaf-coderunner`` in the code container of a workflow box.

``serve(scratch)`` creates the socket the executor connects to and runs each invocation in a fresh,
limited subprocess (``sandbox``); ``helper`` is the channel's wire format and limits.
"""

from oaf_box.coderunner.helper import CODE_UID, EXECUTOR_UID, SCRATCH_DIR, SOCKET_NAME
from oaf_box.coderunner.server import invoke, main, serve

__all__ = ["CODE_UID", "EXECUTOR_UID", "SCRATCH_DIR", "SOCKET_NAME", "invoke", "main", "serve"]
