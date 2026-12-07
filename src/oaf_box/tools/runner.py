# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``BuiltinToolRunner``: M05's ``ToolRunner.execute`` for the six built-in tools (S10-2, S30-5).

``execute`` validates the call's input against the tool's descriptor, runs the tool, and validates
its output. **Nothing is raised to the caller**: a failure the tool means (``ToolFailure``) comes
back as ``ToolResult.error`` with its code, and anything else that goes wrong inside a tool comes
back as ``platform.internal`` with a fixed message, never the exception's text (which may hold a
path or a value the agent should not be shown).

``files.list``, ``files.read``, ``git.open_pull_request`` and both ``github.*`` tools' results are
**always** ``untrusted=True``, success or error (``UNTRUSTED_RESULT_TOOLS``): repository content is
outside content, and the other three's results come from the GitHub routes. ``files.write`` results
are not.

The library does not decide approval, write the ledger or retry (M05 section 2); its caller does.
"""

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from oaf_kernel.contracts.m05_tools import (
    UNTRUSTED_RESULT_TOOLS,
    ToolCall,
    ToolDescriptor,
    ToolError,
    ToolResult,
)
from pydantic import SecretStr

from oaf_box import schemas
from oaf_box.broker_access import BrokerAccess
from oaf_box.tools.catalogue import builtin_tools
from oaf_box.tools.errors import ToolFailure
from oaf_box.tools.files import Workspace
from oaf_box.tools.git import GitBinding, PullRequestOpener
from oaf_box.tools.github import PullRequestReviewer

__all__ = ["CHECKOUT_PATH", "BuiltinToolRunner"]

#: Where M9 puts the checkout in a box (M07 *The minimal engine in slice 2*).
CHECKOUT_PATH = "/w/repo"

Handler = Callable[[dict[str, Any]], dict[str, Any]]


class BuiltinToolRunner:
    """The in-box tool library: ``execute`` over the six built-in tools.

    ``checkout`` is the repository checkout the file tools are confined to. ``git`` and
    ``broker_token`` are needed by ``git.open_pull_request`` and both ``github.*`` tools; without
    them those tools answer ``tool.not_found``, as they would for a run whose agent has no ``git``
    setting. ``github.post_pull_request_review`` also needs ``git.run_id``, the id its marker
    carries, and answers ``tool.not_found`` without it. ``broker_access`` gives each networked git
    command its lease (``oaf_box.broker_access``); it is required whenever ``broker_token``
    is given, so the broker token never reaches a git child by default.
    """

    def __init__(
        self,
        *,
        checkout: str | Path = CHECKOUT_PATH,
        git: GitBinding | None = None,
        broker_token: SecretStr | None = None,
        broker_access: BrokerAccess | None = None,
    ) -> None:
        if broker_token is not None and broker_access is None:
            raise ValueError("a runner given the broker token needs a broker_access for git")
        self.workspace = Workspace(checkout)
        self._tools = {(d.tool_id, d.schema_version): d for d in builtin_tools()}
        self._secrets = [broker_token.get_secret_value()] if broker_token else []
        self.opener: PullRequestOpener | None = None
        self.reviewer: PullRequestReviewer | None = None
        handlers: dict[str, Handler] = {
            "files.list": self.workspace.list,
            "files.read": self.workspace.read,
            "files.write": self.workspace.write,
        }
        if git is not None and broker_token is not None and broker_access is not None:
            self.opener = PullRequestOpener(self.workspace.root, git, broker_token, broker_access)
            handlers["git.open_pull_request"] = self.opener.open
            self.reviewer = PullRequestReviewer(git, broker_token)
            handlers["github.get_pull_request_files"] = self.reviewer.pull_request_files
            if git.run_id is not None:
                handlers["github.post_pull_request_review"] = self.reviewer.post_review
        self._handlers = handlers

    @property
    def descriptors(self) -> tuple[ToolDescriptor, ...]:
        """The descriptors of the tools this runner runs (what the engine offers the model)."""
        return builtin_tools()

    async def execute(self, call: ToolCall) -> ToolResult:
        started = time.monotonic()
        untrusted = call.tool_id in UNTRUSTED_RESULT_TOOLS

        def result(
            output: dict[str, Any] | None = None, error: ToolError | None = None
        ) -> ToolResult:
            elapsed = int((time.monotonic() - started) * 1000)
            return ToolResult(output=output, error=error, untrusted=untrusted, duration_ms=elapsed)

        try:
            output = await self._execute(call)
        except ToolFailure as failure:
            return result(error=ToolError(code=failure.code, message=self._scrub(failure.message)))
        except Exception:
            # The exception's text stays here: it may name a path, a command or a value.
            message = "the tool failed inside the box"
            return result(error=ToolError(code="platform.internal", message=message))
        return result(output=output)

    async def _execute(self, call: ToolCall) -> dict[str, Any]:
        descriptor = self._tools.get((call.tool_id, call.schema_version))
        if descriptor is None:
            if any(tool_id == call.tool_id for tool_id, _ in self._tools):
                raise ToolFailure("tool.version_not_found")
            raise ToolFailure("tool.not_found")
        handler = self._handlers.get(call.tool_id)
        if handler is None:
            raise ToolFailure("tool.not_found", "this run has no repository for this tool")
        _check(descriptor.input_schema, call.input, "tool.input_invalid")
        output = await asyncio.to_thread(handler, dict(call.input))
        _check(descriptor.output_schema, output, "tool.output_invalid")
        return output

    def _scrub(self, message: str) -> str:
        for secret in self._secrets:
            if secret:
                message = message.replace(secret, "[secret]")
        return message


def _check(schema: dict[str, Any], value: Any, code: str) -> None:
    # Through ``oaf_box.schemas``: nothing is ever fetched, and a schema that cannot be applied
    # is a failure the tool returns, never an exception.
    side = "input" if code == "tool.input_invalid" else "output"
    uncheckable = ToolFailure(code, schemas.message(side, schemas.UNCHECKABLE))
    if not schemas.applicable(schema):
        raise uncheckable
    try:
        error = next(iter(schemas.validator(schema).iter_errors(value)), None)
    except Exception:  # noqa: BLE001 - the last line: applying a schema never raises out of here
        raise uncheckable from None
    if error is not None:
        # The rule and, for an input, the schema's own names of what it wanted, never a value.
        detail = schemas.explain(schema, value) if side == "input" else ""
        raise ToolFailure(code, schemas.message(side, str(error.validator), detail))
