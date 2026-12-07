# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The one internal exception the built-in tools raise to say "return this error to the agent"."""

from oaf_kernel.errors import assert_known_code


class ToolFailure(Exception):
    """A failure a tool returns as ``ToolResult.error`` (M05 section 2; S10-7).

    ``code`` is a catalogued error code. ``message`` is for the agent: it names a rule or a cause,
    never a secret value (the runner also scrubs the broker token from it before it leaves).
    """

    def __init__(self, code: str, message: str = "") -> None:
        assert_known_code(code)
        super().__init__(code)
        self.code = code
        self.message = message
