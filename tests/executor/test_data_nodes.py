# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Data nodes over resolved settings, and the guard that the box never evaluates an expression."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from oaf_box.executor import data_nodes
from oaf_box.executor.data_nodes import SettingInvalid
from tests.executor.conftest import Lab, StubTools, assignment

EXECUTOR = Path(__file__).resolve().parents[2] / "src" / "oaf_box" / "executor"
#: The expression library and the CEL implementations it could sit on.
EXPRESSION_MODULES = (
    "oaf_kernel.expressions",
    "celpy",
    "cel",
    "cel_expr_python",
    "common_expression_language",
)
#: The CEL implementations alone: what the probe refuses to import.
CEL_IMPLEMENTATIONS = EXPRESSION_MODULES[1:]


def _imported(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _is_expression(name: str) -> bool:
    return any(name == m or name.startswith(f"{m}.") for m in EXPRESSION_MODULES)


def test_data_nodes_never_import_the_expression_library() -> None:
    """M8 alone evaluates expressions; the box applies what M9 resolved (ADR 0003).

    Two checks: no executor module names an expression module, and importing the executor and
    running every data node in a fresh interpreter never evaluates one: the CEL implementations
    are blocked from being imported at all, and every entry point of the kernel's expression
    library that parses, checks, renders or evaluates (in this process or in a worker process) is
    replaced by one that fails the probe.

    Since oaf-kernel's M08 contract types took ``oaf_kernel.expressions.models`` (oaf-kernel#191 and
    later), importing M09's contract (``oaf_box.agent.client`` does) loads the
    ``oaf_kernel.expressions`` package itself, so the package can no longer be blocked by name
    (oaf-engines#5). What the box must never do is evaluate, and that is what is blocked."""
    modules = sorted(EXECUTOR.glob("*.py"))
    assert modules, "no executor module found"
    for path in modules:
        assert not [n for n in _imported(path) if _is_expression(n)], path.name
    probe = f"""
import sys
blocked = {CEL_IMPLEMENTATIONS!r}
class Block:
    def find_spec(self, name, path=None, target=None):
        if any(name == m or name.startswith(m + ".") for m in blocked):
            raise ImportError("expression module imported: " + name)
        return None
sys.meta_path.insert(0, Block())
import oaf_box.executor
from oaf_box.executor import data_nodes as d
import oaf_kernel.expressions as ex
from oaf_kernel.expressions import engine, worker
def refuse(*args, **kwargs):
    raise RuntimeError("expression evaluated in the box")
for name in ("parse", "check", "evaluate", "render"):
    setattr(ex.CelExpressionLibrary, name, refuse)
for module, names in ((engine, ("compiled",)), (worker, ("default_pool", "WorkerPool"))):
    for name in names:
        assert hasattr(module, name), name
        setattr(module, name, refuse)
d.set_item({{"a": 1}}, {{"fields": {{"b": 2}}}})
d.map_item({{"a": 1}}, {{"fields": {{"b": 2}}}})
d.filter_item({{"a": 1}}, {{"keep": True}})
d.sort_items([{{"a": 1}}], [{{"key": 1}}])
d.aggregate([{{"a": 1}}], [{{"op": "sum", "value": 1}}])
print("clean")
"""
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "clean"


async def test_filter_sort_aggregate_on_resolved_settings(lab: Lab) -> None:
    """Each node applies only the values M9 resolved, one per item, through the executor."""
    items = [
        {"name": n, "team": t, "points": p}
        for n, t, p in [("ana", "red", 3), ("bo", "blue", 5), ("cy", "red", 3), ("di", "blue", 1)]
    ]
    o = lab.api.orchestrator
    o.assign_step(
        lab.run_id,
        assignment("data.filter", items, [{"keep": k} for k in (True, False, True, True)]),
    )
    o.assign_step(
        lab.run_id,
        assignment(
            "data.sort",
            items,
            [{"key": i["points"], "order": "desc"} for i in items],
            mode="all_items",
        ),
    )
    o.assign_step(
        lab.run_id,
        assignment(
            "data.aggregate",
            items,
            [{"op": "sum", "value": i["points"], "group_by": i["team"]} for i in items],
            mode="all_items",
        ),
    )
    o.assign_step(
        lab.run_id,
        assignment("data.aggregate", items, [{"op": "count"} for _ in items], mode="all_items"),
    )
    await lab.executor(lab.box(), StubTools(())).run()
    filtered, ordered, summed, counted = (r.outputs["main"] for r in o.step_results(lab.run_id))
    assert [i["name"] for i in filtered] == ["ana", "cy", "di"]  # type: ignore[index, union-attr]
    # Stable: ana and cy tie on 3 and keep their input order.
    assert [i["name"] for i in ordered] == ["bo", "ana", "cy", "di"]  # type: ignore[index, union-attr]
    assert summed == [{"group": "red", "sum": 6}, {"group": "blue", "sum": 6}]
    assert counted == [{"count": 4}]


def test_set_merges_and_map_replaces() -> None:
    item = {"a": 1, "b": 2}
    assert data_nodes.set_item(item, {"fields": {"b": 3, "c": 4}}) == [{"a": 1, "b": 3, "c": 4}]
    assert data_nodes.map_item(item, {"fields": {"c": 4}}) == [{"c": 4}]
    assert item == {"a": 1, "b": 2}


@pytest.mark.parametrize("keep", ["true", 1, None, [], {}])
def test_filter_refuses_a_keep_that_is_not_a_boolean(keep: object) -> None:
    """Truthiness is not ``true``: a string or a number is refused, never read as keep."""
    with pytest.raises(SettingInvalid) as invalid:
        data_nodes.filter_item({"a": 1}, {"keep": keep})
    assert invalid.value.setting == "keep"


def test_sort_ascending_is_stable_and_refuses_keys_with_no_common_order() -> None:
    items = [{"i": 0}, {"i": 1}, {"i": 2}]
    assert data_nodes.sort_items(items, [{"key": 2}, {"key": 1}, {"key": 1}]) == [
        {"i": 1},
        {"i": 2},
        {"i": 0},
    ]
    with pytest.raises(SettingInvalid):
        data_nodes.sort_items(items, [{"key": 1}, {"key": "a"}, {"key": 2}])
    with pytest.raises(SettingInvalid):
        data_nodes.sort_items(
            items, [{"key": 1, "order": "asc"}, {"key": 2, "order": "desc"}, {"key": 3}]
        )


def test_aggregate_ops() -> None:
    values = [4, 1.5, 9]
    for op, expected in [("sum", 14.5), ("min", 1.5), ("max", 9), ("list", values), ("count", 3)]:
        settings = [{"op": op, "value": v} for v in values]
        assert data_nodes.aggregate([{}] * 3, settings) == [{op: expected}]
    with pytest.raises(SettingInvalid):
        data_nodes.aggregate([{}] * 2, [{"op": "sum", "value": 1}, {"op": "sum", "value": True}])
    with pytest.raises(SettingInvalid):
        data_nodes.aggregate([{}], [{"op": "median", "value": 1}])


def test_aggregate_over_no_items_keeps_its_settings() -> None:
    """With no items there are no per-item settings, so ``op`` comes from the one settings dict M9
    sent: ``count`` is 0, not a refusal."""
    assert data_nodes.aggregate([], [], {"op": "count"}) == [{"count": 0}]
    assert data_nodes.aggregate([], [], {"op": "sum"}) == [{"sum": 0}]
    assert data_nodes.aggregate([], [], {"op": "max"}) == [{"max": None}]
    assert data_nodes.aggregate([], [], {"op": "list"}) == [{"list": []}]
    assert data_nodes.aggregate([], [], {"op": "count", "group_by": None}) == []


async def test_aggregate_over_empty_input_through_the_executor(lab: Lab) -> None:
    lab.api.orchestrator.assign_step(
        lab.run_id, assignment("data.aggregate", [], {"op": "count"}, mode="all_items")
    )
    await lab.executor(lab.box(), StubTools(())).run()
    [result] = lab.api.orchestrator.step_results(lab.run_id)
    assert result.outputs["main"] == [{"count": 0}]
