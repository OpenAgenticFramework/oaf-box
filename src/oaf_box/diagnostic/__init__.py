# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The diagnostic task's box side (M09 *The diagnostic task*, phase 2 Gaps G3 and G32) and the
isolation probe M10's runner check runs from inside a box. See ``docs/SPEC.md``."""

from oaf_box.diagnostic.probes import IsolationTargets, probe_isolation
from oaf_box.diagnostic.runner import main, run_diagnostic, self_test
from oaf_box.diagnostic.script import DiagnosticInput, ScriptInvalid, parse_script

__all__ = [
    "DiagnosticInput",
    "IsolationTargets",
    "ScriptInvalid",
    "main",
    "parse_script",
    "probe_isolation",
    "run_diagnostic",
    "self_test",
]
