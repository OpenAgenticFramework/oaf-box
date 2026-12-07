# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The six built-in tools' descriptors, read from ``builtin_tools.json``.

The JSON file is the one source of the tools' input and output schemas (S10-2, S30-5): ``oaf-api``'s
static catalogue ships the same six descriptors, and its copy must equal this file byte for byte.
"""

import json
from functools import cache
from importlib.resources import files

from oaf_kernel.contracts.m05_tools import BUILTIN_TOOL_IDS, ToolDescriptor

__all__ = ["BUILTIN_TOOLS", "builtin_tools"]


@cache
def builtin_tools() -> tuple[ToolDescriptor, ...]:
    """The descriptors, in ``BUILTIN_TOOL_IDS`` order."""
    raw = json.loads(files("oaf_box.tools").joinpath("builtin_tools.json").read_text("utf-8"))
    tools = tuple(ToolDescriptor.model_validate(item) for item in raw)
    if tuple(t.tool_id for t in tools) != BUILTIN_TOOL_IDS:
        raise RuntimeError("builtin_tools.json does not hold exactly the built-in tools")
    return tools


BUILTIN_TOOLS: tuple[ToolDescriptor, ...] = builtin_tools()
