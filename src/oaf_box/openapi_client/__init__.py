# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The in-box OpenAPI executor (M05 B5, OpenAgenticFramework#598): imported API operations, run
against their pinned descriptors.

An imported operation is not a package. ``oaf-api`` registers one ``ToolDescriptor`` per chosen
operation with ``source == "openapi"`` and its ``http_call``; a published agent pins one schema
version of each. ``OpenApiToolExecutor`` builds the request from the pinned ``http_call`` and sends
it on the import's connection route (``<connection id>.<opi id>``) or, with no connection, on the
credential-free route of the server host (``free.<host>``), the broker token its only credential.

``BoxToolRunner(openapi_tools=...)`` is how a box uses it; the executor is public for tests.
"""

from oaf_box.openapi_client.executor import (
    CALL_TIMEOUT_S,
    MAX_BODY_BYTES,
    MAX_REQUEST_BODY_BYTES,
    OpenApiToolExecutor,
    import_id_of,
)

__all__ = [
    "CALL_TIMEOUT_S",
    "MAX_BODY_BYTES",
    "MAX_REQUEST_BODY_BYTES",
    "OpenApiToolExecutor",
    "import_id_of",
]
