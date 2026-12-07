# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The data nodes, over **resolved settings** only (M08 catalogue; P4S-7).

M9 evaluates every expression of a node's settings in the orchestrator, with the expression library;
the box never evaluates one (ADR 0003, Phase 4 global constraints). So these functions take the
items and the settings M9 resolved, one dict per item, and only apply them. This module must never
import ``oaf_kernel.expressions`` (``test_data_nodes_never_import_the_expression_library``).

* ``data.set`` — the item with the resolved ``fields`` merged in;
* ``data.map`` — the resolved ``fields`` replace the item;
* ``data.filter`` — keeps the items whose resolved ``keep`` is ``true``;
* ``data.sort`` — by the resolved ``key``, stable, ``order`` ``asc`` (default) or ``desc``;
* ``data.aggregate`` — once for all items: ``count``, ``sum``, ``min``, ``max`` or ``list`` over
  the resolved ``value``, per group of the resolved ``group_by`` when it is set.

A setting of the wrong shape is a ``SettingInvalid`` naming the setting, never its value: per item
in ``per_item`` mode, for the whole step in ``all_items`` mode.
"""

import json
import math
from collections.abc import Callable, Sequence
from typing import Any

from oaf_kernel.contracts.m09_orchestrator import Item

__all__ = [
    "AGGREGATE_OPS",
    "DATA_KINDS",
    "PER_ITEM_KINDS",
    "SettingInvalid",
    "aggregate",
    "filter_item",
    "map_item",
    "set_item",
    "sort_items",
]

AGGREGATE_OPS = ("count", "sum", "min", "max", "list")


class SettingInvalid(Exception):
    """A resolved setting is missing or of the wrong type. ``setting`` is its name."""

    def __init__(self, setting: str) -> None:
        super().__init__(f"the resolved setting {setting!r} is not valid for this node")
        self.setting = setting


def _fields(settings: dict[str, Any]) -> dict[str, Any]:
    fields = settings.get("fields")
    if not isinstance(fields, dict):
        raise SettingInvalid("fields")
    return fields


def set_item(item: Item, settings: dict[str, Any]) -> list[Item]:
    """``data.set``: the resolved fields merged into the item (they win)."""
    return [{**item, **_fields(settings)}]


def map_item(item: Item, settings: dict[str, Any]) -> list[Item]:
    """``data.map``: the resolved fields are the new item."""
    return [dict(_fields(settings))]


def filter_item(item: Item, settings: dict[str, Any]) -> list[Item]:
    """``data.filter``: the item when its resolved ``keep`` is ``true``; nothing when ``false``.
    Anything but a boolean is refused rather than read as truthy."""
    keep = settings.get("keep")
    if not isinstance(keep, bool):
        raise SettingInvalid("keep")
    return [item] if keep else []


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _comparable(values: Sequence[Any], setting: str) -> None:
    """All numbers or all strings: anything else has no order everybody would agree on."""
    if not values:
        return
    if all(_is_number(v) for v in values) or all(isinstance(v, str) for v in values):
        return
    raise SettingInvalid(setting)


def _one(settings: Sequence[dict[str, Any]], name: str, default: Any) -> Any:
    """A setting that is the same for every item (``order``, ``op``)."""
    values = {json.dumps(s.get(name, default), sort_keys=True) for s in settings}
    if len(values) > 1:
        raise SettingInvalid(name)
    return settings[0].get(name, default) if settings else default


def sort_items(items: list[Item], settings: list[dict[str, Any]]) -> list[Item]:
    """``data.sort``: stable, by each item's resolved ``key``."""
    order = _one(settings, "order", "asc")
    if order not in ("asc", "desc"):
        raise SettingInvalid("order")
    if any("key" not in s for s in settings):
        raise SettingInvalid("key")
    keys = [s["key"] for s in settings]
    _comparable(keys, "key")
    ranked = sorted(range(len(items)), key=lambda i: keys[i], reverse=order == "desc")
    return [items[i] for i in ranked]


def _sum(values: list[Any]) -> Any:
    if not all(_is_number(v) for v in values):
        raise SettingInvalid("value")
    return sum(values)


def _extreme(pick: Callable[[list[Any]], Any]) -> Callable[[list[Any]], Any]:
    def apply(values: list[Any]) -> Any:
        _comparable(values, "value")
        return pick(values) if values else None

    return apply


_OPS: dict[str, Callable[[list[Any]], Any]] = {
    "count": len,
    "sum": _sum,
    "min": _extreme(min),
    "max": _extreme(max),
    "list": list,
}


def aggregate(
    items: list[Item], settings: list[dict[str, Any]], common: dict[str, Any] | None = None
) -> list[Item]:
    """``data.aggregate``: one output item, ``{<op>: result}``, or one per group in first-seen
    order, ``{"group": <key>, <op>: result}``.

    ``common`` is the one settings dict M9 sent when no setting is per item; with no input items it
    is the only place ``op`` is, so an empty input still aggregates: ``count`` is 0, ``sum`` 0,
    ``min`` and ``max`` null, ``list`` empty, and grouped, no group at all."""
    op = _one(settings, "op", None) if settings else (common or {}).get("op")
    if op not in _OPS:
        raise SettingInvalid("op")
    if op != "count" and any("value" not in s for s in settings):
        raise SettingInvalid("value")
    grouped = any("group_by" in s for s in settings) or (
        not settings and "group_by" in (common or {})
    )
    if grouped and not all("group_by" in s for s in settings):
        raise SettingInvalid("group_by")
    groups: dict[str, tuple[Any, list[Any]]] = {}
    for s in settings:
        key = s.get("group_by")
        try:
            label = json.dumps(key, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError):
            raise SettingInvalid("group_by") from None
        groups.setdefault(label, (key, []))[1].append(s.get("value"))
    if not grouped:
        values = [s.get("value") for s in settings]
        return [{op: _OPS[op](values)}]
    return [{"group": key, op: _OPS[op](values)} for key, values in groups.values()]


#: Kinds applied once per item, and their function.
PER_ITEM_KINDS: dict[str, Callable[[Item, dict[str, Any]], list[Item]]] = {
    "data.set": set_item,
    "data.map": map_item,
    "data.filter": filter_item,
}
#: Every data kind this executor runs (``data.code`` is the code runner's, P4-4c).
DATA_KINDS = frozenset({*PER_ITEM_KINDS, "data.sort", "data.aggregate"})
