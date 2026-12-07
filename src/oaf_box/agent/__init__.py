# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The box agent (M10 owns it; code here, phase 2 Gaps G43): tokens, the API client with fencing,
the run's events, and the box's lifetime. See ``docs/SPEC.md`` and M10 *The box agent*."""

from oaf_box.agent.client import BoxClient
from oaf_box.agent.errors import (
    EXIT_CONFIG,
    EXIT_NOPERM,
    EXIT_OK,
    EXIT_SOFTWARE,
    EXIT_TEMPFAIL,
    BoxStop,
    StaleFencing,
    TokenExpired,
)
from oaf_box.agent.events import EventSender
from oaf_box.agent.main import run_box
from oaf_box.agent.tokens import BoxTokens, TokenUnavailable

__all__ = [
    "EXIT_CONFIG",
    "EXIT_NOPERM",
    "EXIT_OK",
    "EXIT_SOFTWARE",
    "EXIT_TEMPFAIL",
    "BoxClient",
    "BoxStop",
    "BoxTokens",
    "EventSender",
    "StaleFencing",
    "TokenExpired",
    "TokenUnavailable",
    "run_box",
]
