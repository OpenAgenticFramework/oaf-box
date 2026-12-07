# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""M05's in-box tool library, the slices 2 to 4 subset: ``execute`` over six built-in tools.

The public API, all of it (what ``oaf-engines``' minimal engine uses):

* ``BuiltinToolRunner(checkout=..., git=..., broker_token=...)`` and its ``execute(call) ->
  ToolResult`` (the kernel's ``ToolRunner`` protocol) and ``descriptors``;
* ``GitBinding`` and ``GitBinding.from_run_spec(checkout, routes, run_id=...)``: the run's
  repository, base branch, run branch, ``github_api`` route, commit identity and run id (the
  review tool's marker);
* ``BUILTIN_TOOLS``: the six ``ToolDescriptor``s (from ``builtin_tools.json``);
* ``CHECKOUT_PATH`` and the size caps ``MAX_READ_BYTES``, ``MAX_WRITE_BYTES``,
  ``MAX_LIST_ENTRIES``.

Everything else in this package is internal.
"""

from oaf_box.tools.catalogue import BUILTIN_TOOLS
from oaf_box.tools.files import MAX_LIST_ENTRIES, MAX_READ_BYTES, MAX_WRITE_BYTES
from oaf_box.tools.git import DEFAULT_AUTHOR_EMAIL, DEFAULT_AUTHOR_NAME, GitBinding
from oaf_box.tools.runner import CHECKOUT_PATH, BuiltinToolRunner

__all__ = [
    "BUILTIN_TOOLS",
    "CHECKOUT_PATH",
    "DEFAULT_AUTHOR_EMAIL",
    "DEFAULT_AUTHOR_NAME",
    "MAX_LIST_ENTRIES",
    "MAX_READ_BYTES",
    "MAX_WRITE_BYTES",
    "BuiltinToolRunner",
    "GitBinding",
]
