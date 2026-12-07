# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The meta assistant's platform tools, the package ``oaf/assistant`` (M15 section 3, Task 8a).

The tools of M15 section 3, each wrapping public operations of M06, M05, M09 and M15 (phase 3) and
M08 (phase 4, the workflow tools) under the assistant run's own on-behalf-of credential (R12, R20).
The package ships like ``oaf/builtin``: a manifest (``oaf-extension.json``), one pure-Python wheel
of the modules beside this file (packed under the top-level name ``oaf_assistant``), an identity
digest and a detached signature by the platform publisher, built and verified by
``oaf_box.builtin.build`` (``--package assistant``).

The modules beside this file use **the standard library only**: ``_api`` (the steps and the one
operation each wraps), ``agents``, ``tools``, ``connections``, ``runs``, ``onboarding``,
``workflows`` and ``record``. ``executor`` (``AssistantToolExecutor``, the box side that makes
the calls with the run token and reports one ``run.tool_call`` line per call) is not part of the
wheel. This file imports nothing, so the wheel's package needs nothing else either.
"""
