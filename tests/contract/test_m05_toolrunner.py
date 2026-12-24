# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The kernel's ``ToolRunnerSuite`` (M05 section 7) against the real ``BoxToolRunner``.

One runner holds both halves of what the suite asks for:

* the **built-in tools**, through ``BuiltinToolRunner`` on a real checkout cloned through the
  kernel's fake broker from the kernel's fake forge (``tests/support.py``), so
  ``git.open_pull_request``'s success case really commits, pushes and opens a pull request;
* **extension packages** (P3-1b), built as real wheels and signed with the kernel's test kit
  (``tests/library/packages.py``), mounted the way the runner mounts them, verified against the
  kernel's test trust root and installed offline into a venv per package by ``uv``.

The harness is ``in_process``: the contract plugin then allows no skip at all, so the one
``REAL_ONLY`` name, ``test_prepare_box_refuses_abi_mismatch``, runs here against a real ABI check.
"""

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
from oaf_kernel.contracts.m05_tools import PackageMount, ToolCall, ToolRunner
from oaf_kernel.testing.harness import REAL_ONLY, SUITES
from oaf_kernel.testing.m05_packages import default_trust
from oaf_kernel.testing.m05_tools import ToolRunnerSuite

from oaf_box.assistant_tools.executor import AssistantToolExecutor
from oaf_box.library import BoxToolRunner
from oaf_box.tools import BuiltinToolRunner
from tests.assistant_tools.fake import CONVERSATION_ID, FakeAssistantApi
from tests.assistant_tools.test_tools import _descriptors
from tests.library.conftest import ENTRY_POINTS, GOLDEN, Lab
from tests.support import REPOSITORY, Forge, forge

_RAISED = "planted failure inside the tool: /w/repo/secret-path"

# A call of each tool that passes input validation, so the planted failure is what fails it.
_VALID = {
    "files.list": {"path": "."},
    "files.read": {"path": "README.md"},
    "files.write": {"path": "notes.txt", "content": "a note\n"},
    "git.open_pull_request": {"title": "Add a note", "body": "From the contract suite."},
    "github.get_pull_request_files": {"number": 1},
    "github.post_pull_request_review": {"number": 1, "verdict": "comment", "body": "Looks fine."},
}
# A pull request number the forge has never handed out: both github.* tools fail on it.
_MISSING_PULL = 9999


def _call(
    tool_id: str, given: dict[str, Any], key: str | None = None, *, schema_version: int = 1
) -> ToolCall:
    return ToolCall(
        tool_id=tool_id, schema_version=schema_version, input=given, idempotency_key=key
    )


class BoxToolRunnerHarness:
    kind: Literal["fake", "in_process", "http"] = "in_process"

    def __init__(self, made: Forge, lab: Lab) -> None:
        self.forge = made
        self.lab = lab
        self.builtins: BuiltinToolRunner = made.runner()
        self.trust = default_trust()
        self._trusted = lab.build()
        self._records = lab.root / "records"
        self._records.mkdir()
        self.runner: BoxToolRunner = lab.runner(builtins=self.builtins)
        self._prepared = False

    async def _ready(self) -> None:
        if not self._prepared:
            await self.runner.prepare_box([self.trusted_mount()], self.trust)
            self._prepared = True

    # --- the built-in tools (slices 2 to 4) ---

    def raising_call(self, tool_id: str) -> tuple[ToolCall, str]:
        """The tool itself raises: its handler is replaced, for one call, by one that raises an
        ordinary exception carrying a path, as a tool hitting an unexpected OS error would."""
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = self.builtins._handlers
        original = handlers[tool_id]

        def raises(given: dict[str, Any]) -> dict[str, Any]:
            handlers[tool_id] = original
            raise RuntimeError(_RAISED)

        handlers[tool_id] = raises
        return _call(tool_id, _VALID[tool_id]), _RAISED

    def failing_call(self) -> tuple[ToolCall, str]:
        return _call("files.read", {"path": "../x"}), "tool.path_outside_workspace"

    def unknown_outcome_call(self) -> tuple[ToolRunner, ToolCall]:
        """The library reports one as a result for the platform's own tools: ``createPendingAction``
        answered 503, which says nothing about whether it was saved."""
        api = FakeAssistantApi()
        api.fail_next("createPendingAction", "upstream.gone_quiet", status=503)
        executor = AssistantToolExecutor(
            api.client(),
            conversation_id=CONVERSATION_ID,
            mode="build_workflow",  # its helper agent needs no test of its own
            descriptors=_descriptors(),
        )
        # Schema version 2 since oaf/assistant 0.9.0 (OpenAgenticFramework#750).
        call = _call("agents.request_publish", {"agent_id": api.add_agent()}, schema_version=2)
        return BoxToolRunner(assistant=executor), call

    def success_call(self, tool_id: str) -> ToolCall:
        if tool_id == "git.open_pull_request":
            # A change in the checkout for the pull request to carry.
            (self.forge.checkout / "CHANGELOG.md").write_text("- a change\n")
        if tool_id.startswith("github."):
            # A pull request by someone else, with one file, for the tool to read or review.
            number = self.forge.github.add_pull_request(
                REPOSITORY,
                author="someone-else",
                files=[
                    {
                        "filename": "a.py",
                        "status": "added",
                        "additions": 1,
                        "deletions": 0,
                        "patch": "@@ -0,0 +1 @@\n+print(1)",
                    }
                ],
            )
            return _call(tool_id, {**_VALID[tool_id], "number": number})
        return _call(tool_id, _VALID[tool_id])

    def error_call(self, tool_id: str) -> ToolCall:
        if tool_id == "git.open_pull_request":
            # Built before the success call runs, so it must fail whatever that call left behind:
            # a missing title fails input validation, which is still a git.open_pull_request
            # result and still untrusted. (Nothing-to-commit is in tests/tools.)
            return _call(tool_id, {"body": "no title"})
        if tool_id.startswith("github."):
            # GitHub answers 404 for the pull request: github.not_found, still untrusted.
            return _call(tool_id, {**_VALID[tool_id], "number": _MISSING_PULL})
        return _call(tool_id, {"path": "../x"})

    # --- extension packages (P3-1b) ---

    def trusted_mount(self) -> PackageMount:
        return self.lab.mount(self._trusted)

    def tampered_mount(self) -> PackageMount:
        """The golden package's archive changed after its identity was signed."""
        return self.lab.mount(self.lab.build(tamper=True, version="1.0.1"))

    def mismatched_mount(self) -> PackageMount:
        """Signed, but one manifest tool has no entry point in the code."""
        tools = [*GOLDEN, {**GOLDEN[0], "name": "acme.missing"}]
        return self.lab.mount(self.lab.build(tools, version="1.0.2"))

    def abi_mismatched_mount(self) -> PackageMount:
        """Signed, but built for a Python this image does not run."""
        return self.lab.mount(self.lab.build(version="1.0.3", python="cp39"))

    def schema_calls(self) -> tuple[ToolCall, ToolCall]:
        return _call("acme.echo", {"text": 7}), _call("acme.bad_output", {})

    def idempotency_calls(self, key: str) -> tuple[ToolCall, ToolCall]:
        accepting = _call("acme.keyed", {"record": str(self._records / "acme.keyed")}, key)
        refusing = _call("acme.echo", {"record": str(self._records / "acme.echo")}, key)
        return accepting, refusing

    def received_idempotency_key(self, tool_id: str) -> str | None:
        recorded = self._records / tool_id
        if not recorded.exists():
            return None
        return recorded.read_text() or None

    def reconcile_calls(self) -> tuple[ToolCall, ToolCall]:
        answer = {"outcome": "done", "result": {"id": "sent-1"}}
        return _call("acme.echo", {}), _call("acme.send", {"answer": answer}, "idem-reconcile")


class _PreparingRunner:
    """The suite calls ``execute`` and ``reconcile`` on package tools without a ``prepare_box``
    of its own (a box always prepares first), so the harness prepares the golden package once
    before the first such call."""

    def __init__(self, harness: BoxToolRunnerHarness) -> None:
        self._harness = harness
        self._runner = harness.runner

    async def prepare_box(self, mounts: Any, trust: Any) -> None:
        await self._runner.prepare_box(mounts, trust)

    async def execute(self, call: ToolCall) -> Any:
        if call.tool_id.startswith("acme."):
            await self._harness._ready()
        return await self._runner.execute(call)

    async def reconcile(self, call: ToolCall) -> Any:
        await self._harness._ready()
        return await self._runner.reconcile(call)


class TestToolRunnerOnBoxRunner(ToolRunnerSuite):
    @pytest.fixture
    def harness(self, tmp_path: Path) -> Iterator[BoxToolRunnerHarness]:
        packages = tmp_path / "packages"
        packages.mkdir()
        lab = Lab(tmp_path / "lab", packages, tmp_path / "venvs", default_trust())
        lab.root.mkdir()
        with forge(tmp_path / "forge") as made:
            harness = BoxToolRunnerHarness(made, lab)
            harness.runner = _PreparingRunner(harness)  # type: ignore[assignment]
            yield harness


def test_the_suite_is_the_kernels_and_its_real_only_name_runs_here() -> None:
    assert SUITES["ToolRunnerSuite"] is ToolRunnerSuite
    # The kernel marks the ABI check REAL_ONLY; this harness is in_process, so it runs.
    assert REAL_ONLY.get("ToolRunnerSuite") == frozenset({"test_prepare_box_refuses_abi_mismatch"})
    assert BoxToolRunnerHarness.kind == "in_process"
    assert set(ENTRY_POINTS) == {t["name"] for t in GOLDEN}
