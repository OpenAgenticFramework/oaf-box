# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The box output nodes (M08 catalogue; P4S-12), over resolved settings.

* ``output.webhook`` — a JSON ``POST`` of the resolved ``body`` (``{}`` when unset) to the resolved
  ``path`` under the step's connection, through the pinned ``http.request`` version 2, so it leaves
  through the broker like every other call and is ledgered as a ``write_act``. The step holds only
  its connection's routes and a ``url`` is never read, so it reaches no other site (oaf-api#17).
  The item gains ``webhook``: the tool's output.
* ``output.write_file`` — the resolved ``content`` (text as UTF-8, anything else as compact JSON)
  stored as a run file named ``name`` of type ``content_type``, through M9's ledger like any write
  (pin ``file_pin(kind)``), so a re-claim never stores a second file; the item gains ``file``, a
  ``FileRef``.
* ``output.artifact`` — as ``output.write_file``; the step also reports the files in one
  ``run.output.produced`` (``file_ids``).
* ``output.message`` — through the pinned email or Gmail send tool, with ``to`` (one address or a
  list), ``subject`` and ``body``. The item gains ``message``: the tool's output.
"""

import hashlib
import json
from typing import Any

from oaf_kernel.contracts.m05_tools import ToolResult
from oaf_kernel.contracts.m09_orchestrator import FileRef, Item, ToolPin

from oaf_box.agent.client import BoxClient
from oaf_box.executor.data_nodes import SettingInvalid
from oaf_box.executor.files import write_run_file
from oaf_box.executor.tools import ItemFailed, StepTools

__all__ = [
    "FILE_KINDS",
    "OUTPUT_KINDS",
    "TOOL_OUTPUT_KINDS",
    "file_pin",
    "message",
    "webhook",
    "write_file",
]

TOOL_OUTPUT_KINDS = frozenset({"output.webhook", "output.message"})
FILE_KINDS = frozenset({"output.write_file", "output.artifact"})
OUTPUT_KINDS = TOOL_OUTPUT_KINDS | FILE_KINDS


def _text(settings: dict[str, Any], name: str) -> str:
    value = settings.get(name)
    if not isinstance(value, str) or not value:
        raise SettingInvalid(name)
    return value


async def webhook(
    tools: StepTools, pin: ToolPin, item: Item, settings: dict[str, Any], index: int
) -> Item:
    body = settings.get("body", {})
    if not isinstance(body, dict):
        raise SettingInvalid("body")
    path = _text(settings, "path")
    if not path.startswith("/"):
        raise SettingInvalid("path")
    args = {"method": "POST", "path": path, "json": body}
    return {**item, "webhook": await tools.call(pin, args, index)}


async def message(
    tools: StepTools, pin: ToolPin, item: Item, settings: dict[str, Any], index: int
) -> Item:
    to = settings.get("to")
    recipients = [to] if isinstance(to, str) else to
    if not isinstance(recipients, list) or not recipients:
        raise SettingInvalid("to")
    if not all(isinstance(r, str) and r for r in recipients):
        raise SettingInvalid("to")
    body = settings.get("body")
    if not isinstance(body, str):
        raise SettingInvalid("body")
    args = {"to": recipients, "subject": _text(settings, "subject"), "body": body}
    return {**item, "message": await tools.call(pin, args, index)}


def file_pin(kind: str) -> ToolPin:
    """The ledger's pin for a file output node: a platform write of the node kind itself, with no
    package (as M9's diagnostic pseudo-tools are pinned)."""
    return ToolPin(
        package=None, package_version=None, tool_id=kind, schema_version=1, identity_digest=None
    )


async def write_file(
    client: BoxClient, tools: StepTools, kind: str, item: Item, settings: dict[str, Any], index: int
) -> tuple[Item, str]:
    """The item with its ``file``, and the file id. The write goes through M9's ledger like any
    other, keyed by ``(run, step, item)``, so a step re-run after a lost box answers the file the
    first attempt stored instead of creating a second one. A file write has no reconcile and needs
    none: the ledger key is its ``write_key`` in M18, so a write whose outcome is unknown is made
    again and saves the same one file (OpenAgenticFramework#655)."""
    name = _text(settings, "name")
    content_type = _text(settings, "content_type")
    if "content" not in settings:
        raise SettingInvalid("content")
    content = settings["content"]
    if isinstance(content, str):
        data = content.encode("utf-8")
    else:
        try:
            data = json.dumps(
                content, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode()
        except (TypeError, ValueError):
            raise SettingInvalid("content") from None
    # The digest names the file, not its bytes: a content can be large and is data.
    args = {
        "name": name,
        "content_type": content_type,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }

    async def perform(key: str) -> ToolResult:
        ref = await write_run_file(client, name, content_type, data, key)
        return ToolResult(output=ref.model_dump(mode="json", by_alias=True), untrusted=False)

    # The box's own write of the run's own data: its stored answer is a file reference.
    stored = await tools.ledgered(
        file_pin(kind), args, index, perform, None, replay_untrusted=False
    )
    try:
        ref = FileRef.model_validate(stored)
    except ValueError:
        raise ItemFailed("tool_error") from None
    return {**item, "file": ref.model_dump(mode="json", by_alias=True)}, ref.file_id
