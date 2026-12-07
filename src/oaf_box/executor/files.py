# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Items in and out of a step: lists by reference, run files, the size threshold (Gaps G5, G6).

* ``load_items`` reads a step's input: an inline list, or an ``ItemsRef`` downloaded from M18 and
  parsed as JSON Lines. Every line must be one JSON object, and the file must hold exactly the
  ``count`` it claims; anything else is ``step.file_unreadable``. A download is bounded while it
  is read (``MAX_REFERENCE_BYTES``), so no answer makes the box hold an unbounded list.
* ``store_port`` reports a port's items inline when their compact UTF-8 JSON is within the
  assignment's threshold, and otherwise uploads them as JSON Lines and reports an ``ItemsRef``
  (M09 *Step work* rules: a list over the threshold reported inline is refused). A list over
  ``MAX_REFERENCE_BYTES`` is not stored at all (``OutputTooLarge``): it is the same bound reads
  use, so nothing is written that a box could not read back.
* ``write_run_file`` stores bytes as a run file and answers the item's ``FileRef``. A file is
  always carried by reference, never inlined.
"""

import json
from typing import Any

from oaf_kernel.contracts.m09_orchestrator import (
    BYTES_PER_MB,
    MAX_ITEM_REFERENCE_THRESHOLD_MB,
    FileRef,
    Item,
    ItemsRef,
    port_inline_bytes,
)

from oaf_box.agent.client import BoxClient, FileTooLarge

__all__ = [
    "ITEMS_CONTENT_TYPE",
    "MAX_REFERENCE_BYTES",
    "FileUnreadable",
    "OutputTooLarge",
    "items_jsonl",
    "load_items",
    "load_settings",
    "settings_reference",
    "store_port",
    "write_run_file",
]

#: The content type of a stored list.
ITEMS_CONTENT_TYPE = "application/jsonl"
#: The most a box reads for one stored list: the installation's largest threshold, twice over.
#: A list is stored by reference only once it passes the tenant's threshold, so a list up to this
#: size is one the platform itself chose to hand on; anything longer is refused, not truncated.
MAX_REFERENCE_BYTES = 2 * MAX_ITEM_REFERENCE_THRESHOLD_MB * BYTES_PER_MB


class FileUnreadable(Exception):
    """A list or file this step needs could not be read (``step.file_unreadable``). The message
    names no content."""


class OutputTooLarge(Exception):
    """A port's items are over ``MAX_REFERENCE_BYTES`` even as JSON Lines
    (``step.output_too_large``): the bound a box reads a stored list with, so nothing is stored that
    could not be read back."""


def items_jsonl(items: list[Item]) -> bytes:
    """``items`` as JSON Lines: one compact UTF-8 JSON object per line."""
    return b"".join(
        json.dumps(item, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        + b"\n"
        for item in items
    )


def _parse_jsonl(data: bytes, expected: int) -> list[Any]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise FileUnreadable("the stored list is not UTF-8") from None
    lines = [line for line in text.split("\n") if line.strip()]
    if len(lines) != expected:
        raise FileUnreadable("the stored list does not hold the count it names")
    values: list[Any] = []
    for line in lines:
        try:
            values.append(json.loads(line))
        except ValueError:
            raise FileUnreadable("a line of the stored list is not JSON") from None
    return values


async def _read_reference(client: BoxClient, ref: ItemsRef) -> list[Any]:
    if ref.size_bytes > MAX_REFERENCE_BYTES:
        raise FileUnreadable("the stored list is larger than a box reads")
    try:
        data = await client.read_file(ref.file_id, min(MAX_REFERENCE_BYTES, ref.size_bytes))
    except FileTooLarge:
        raise FileUnreadable("the stored list is longer than it says") from None
    return _parse_jsonl(data, ref.count)


async def load_items(client: BoxClient, items: list[Item] | ItemsRef) -> list[Item]:
    """The step's input items, read from M18 when they come by reference."""
    values = items if isinstance(items, list) else await _read_reference(client, items)
    if not all(isinstance(item, dict) for item in values):
        raise FileUnreadable("an item is not a JSON object")
    return list(values)


_REFERENCE_KEYS = frozenset(ItemsRef.model_fields)


def settings_reference(
    items: list[Item] | ItemsRef, settings: list[dict[str, Any]] | dict[str, Any] | ItemsRef
) -> list[dict[str, Any]] | dict[str, Any] | ItemsRef:
    """``resolved_settings`` as M9 meant it. An ``ItemsRef`` there arrives over JSON as a plain
    object, which the contract's union reads as one settings dict (reported on oaf-kernel#190), so
    when the items come by reference (the only case P4S-25 allows a stored settings list) a dict of
    exactly the reference's keys is read as the reference. No node kind has settings by those
    names."""
    if (
        isinstance(items, ItemsRef)
        and isinstance(settings, dict)
        and set(settings) == _REFERENCE_KEYS
    ):
        return ItemsRef.model_validate(settings)
    return settings


async def load_settings(
    client: BoxClient, settings: list[dict[str, Any]] | dict[str, Any] | ItemsRef, count: int
) -> list[dict[str, Any]]:
    """The resolved settings, one per item: a single dict applies to every item; a list (inline or
    stored) must be aligned with the items."""
    if isinstance(settings, dict):
        return [settings] * count
    values = settings if isinstance(settings, list) else await _read_reference(client, settings)
    if len(values) != count or not all(isinstance(v, dict) for v in values):
        raise FileUnreadable("the resolved settings are not aligned with the items")
    return list(values)


async def store_port(client: BoxClient, items: list[Item], threshold: int) -> list[Item] | ItemsRef:
    """Inline within ``threshold`` bytes of compact JSON, else uploaded as JSON Lines."""
    if port_inline_bytes(items) <= threshold:
        return items
    data = items_jsonl(items)
    if len(data) > MAX_REFERENCE_BYTES:
        # The one bound both ways: no box writes a list that no box would read.
        raise OutputTooLarge()
    file_id = await client.save_file("items.jsonl", ITEMS_CONTENT_TYPE, data)
    return ItemsRef(file_id=file_id, count=len(items), size_bytes=len(data))


async def write_run_file(
    client: BoxClient, name: str, content_type: str, data: bytes, write_key: str | None = None
) -> FileRef:
    """Store ``data`` as a file of this run, the one of its ``write_key`` when given; the
    ``FileRef`` an item carries."""
    file_id = await client.save_file(name, content_type, data, write_key)
    return FileRef(file_id=file_id, name=name, content_type=content_type, size=len(data))
