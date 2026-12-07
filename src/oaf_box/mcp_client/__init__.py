# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The in-box MCP client tool (P3-2c): imported MCP tools, run against their pinned snapshot.

An outside MCP server is not a package (ADR 0002 rule 10). ``oaf-api`` imports its ``tools/list``
as immutable snapshots, one ``ToolDescriptor`` per tool with ``source == "mcp"`` (oaf-api#44); a
published agent pins one schema version of each. ``McpToolExecutor`` is the platform-shipped
generic tool that runs those pins in the box: ``tools/call`` sent only to the server's broker
route, input and output validated against the **pinned** schemas, every result untrusted.

``BoxToolRunner(mcp_tools=...)`` is how a box uses it; the executor is public for tests and for
callers that hold only MCP tools.
"""

from oaf_box.mcp_client.executor import (
    IDEMPOTENCY_META_KEY,
    MAX_OUTPUT_BYTES,
    MAX_RESPONSE_BYTES,
    PROTOCOL_VERSION,
    McpToolExecutor,
    server_route,
)

__all__ = [
    "IDEMPOTENCY_META_KEY",
    "MAX_OUTPUT_BYTES",
    "MAX_RESPONSE_BYTES",
    "PROTOCOL_VERSION",
    "McpToolExecutor",
    "server_route",
]
