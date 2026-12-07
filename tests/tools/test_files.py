# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``files.list``, ``files.read`` and ``files.write``: confinement, ``.git``, size caps, untrusted.

These need no forge: a plain directory with a ``.git`` stands in for the checkout.
"""

import os
from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m05_tools import ToolCall, ToolResult

from oaf_box.tools import (
    MAX_LIST_ENTRIES,
    MAX_READ_BYTES,
    MAX_WRITE_BYTES,
    BuiltinToolRunner,
)
from tests.support import git


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "README.md").write_text("# demo\n")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print(1)\n")
    # Outside the checkout: what an escape would reach.
    (tmp_path / "outside.txt").write_text("outside the checkout\n")
    (tmp_path / "outside_dir").mkdir()
    return root


@pytest.fixture
def runner(checkout: Path) -> BuiltinToolRunner:
    return BuiltinToolRunner(checkout=checkout)


async def _run(runner: BuiltinToolRunner, tool_id: str, **given: Any) -> ToolResult:
    return await runner.execute(ToolCall(tool_id=tool_id, schema_version=1, input=given))


def _code(result: ToolResult) -> str | None:
    return result.error.code if result.error is not None else None


async def test_files_tools_refuse_paths_outside_checkout(
    runner: BuiltinToolRunner, checkout: Path, tmp_path: Path
) -> None:
    # The controls: the same tools, inside the checkout, succeed.
    assert _code(await _run(runner, "files.read", path="README.md")) is None
    assert _code(await _run(runner, "files.write", path="src/new.py", content="x")) is None
    assert _code(await _run(runner, "files.list", path="src")) is None

    # Symbolic links that leave the checkout: to a file, to a directory, and one level down.
    (checkout / "link_file").symlink_to(tmp_path / "outside.txt")
    (checkout / "link_dir").symlink_to(tmp_path / "outside_dir")
    (checkout / "src" / "up").symlink_to("../..")
    escapes = [
        "../outside.txt",  # ..
        "src/../../outside.txt",  # .. after a real directory
        str(tmp_path / "outside.txt"),  # absolute, outside
        str(checkout / "README.md"),  # absolute, even naming a file inside
        "/etc/passwd",
        "link_file",  # a link to a file outside
        "link_dir/planted.txt",  # through a link to a directory outside
        "src/up/outside.txt",  # through a relative link that climbs out
    ]
    for path in escapes:
        read = await _run(runner, "files.read", path=path)
        assert (path, _code(read)) == (path, "tool.path_outside_workspace")
        written = await _run(runner, "files.write", path=path, content="planted")
        assert (path, _code(written)) == (path, "tool.path_outside_workspace")
        listed = await _run(runner, "files.list", path=path)
        assert (path, _code(listed)) == (path, "tool.path_outside_workspace")
    # Nothing was written outside, and the file outside is untouched.
    assert (tmp_path / "outside.txt").read_text() == "outside the checkout\n"
    assert not (tmp_path / "outside_dir" / "planted.txt").exists()
    # The refusal names the rule, not the path the agent gave.
    refused = await _run(runner, "files.read", path="../outside.txt")
    assert refused.error is not None and "outside.txt" not in refused.error.message


async def test_files_list_lists_a_link_out_but_never_follows_it(
    runner: BuiltinToolRunner, checkout: Path, tmp_path: Path
) -> None:
    (tmp_path / "outside_dir" / "secret.txt").write_text("outside\n")
    (checkout / "link_dir").symlink_to(tmp_path / "outside_dir")
    listed = await _run(runner, "files.list")
    assert listed.output is not None
    assert "link_dir" in listed.output["paths"]
    assert not any("secret.txt" in p for p in listed.output["paths"])


async def test_files_write_refuses_dot_git(runner: BuiltinToolRunner, checkout: Path) -> None:
    config_before = (checkout / ".git" / "config").read_text()
    for path in (
        ".git/config",
        ".git/hooks/pre-commit",
        "./.git/config",
        "src/../.git/config",
        "src/.git/config",  # a nested repository's metadata too
    ):
        written = await _run(runner, "files.write", path=path, content="[core]\n\thooksPath=x\n")
        assert (path, _code(written)) == (path, "tool.path_outside_workspace")
    # Reaching .git through a link inside the checkout is refused as well.
    (checkout / "meta").symlink_to(".git")
    written = await _run(runner, "files.write", path="meta/config", content="planted")
    assert _code(written) == "tool.path_outside_workspace"
    assert (checkout / ".git" / "config").read_text() == config_before
    assert not (checkout / ".git" / "hooks" / "pre-commit").exists()
    # And .git is neither read nor listed.
    assert _code(await _run(runner, "files.read", path=".git/config")) == (
        "tool.path_outside_workspace"
    )
    listed = await _run(runner, "files.list")
    assert listed.output is not None
    assert not any(p.split("/")[0] == ".git" for p in listed.output["paths"])


async def test_files_read_refuses_a_file_over_its_cap(
    runner: BuiltinToolRunner, checkout: Path
) -> None:
    (checkout / "at_cap.txt").write_bytes(b"a" * MAX_READ_BYTES)
    (checkout / "over_cap.txt").write_bytes(b"a" * (MAX_READ_BYTES + 1))
    at_cap = await _run(runner, "files.read", path="at_cap.txt")
    assert at_cap.output is not None and len(at_cap.output["content"]) == MAX_READ_BYTES
    assert _code(await _run(runner, "files.read", path="over_cap.txt")) == "tool.file_too_large"


async def test_files_write_refuses_content_over_its_cap(
    runner: BuiltinToolRunner, checkout: Path
) -> None:
    over = await _run(runner, "files.write", path="big.txt", content="a" * (MAX_WRITE_BYTES + 1))
    assert _code(over) == "tool.file_too_large"
    assert not (checkout / "big.txt").exists()
    at_cap = await _run(runner, "files.write", path="big.txt", content="a" * MAX_WRITE_BYTES)
    assert at_cap.output == {"path": "big.txt", "bytes": MAX_WRITE_BYTES}


async def test_files_list_stops_at_its_cap_and_says_so(
    runner: BuiltinToolRunner, checkout: Path
) -> None:
    many = checkout / "many"
    many.mkdir()
    for i in range(MAX_LIST_ENTRIES + 5):
        (many / f"f{i:05d}.txt").write_text("")
    listed = await _run(runner, "files.list", path="many")
    assert listed.output is not None
    assert len(listed.output["paths"]) == MAX_LIST_ENTRIES
    assert listed.output["truncated"] is True
    small = await _run(runner, "files.list", path="src")
    assert small.output == {"paths": ["src/app.py"], "truncated": False}


async def test_files_write_creates_directories_and_returns_what_it_wrote(
    runner: BuiltinToolRunner, checkout: Path
) -> None:
    written = await _run(runner, "files.write", path="docs/guide/intro.md", content="héllo\n")
    assert written.output == {"path": "docs/guide/intro.md", "bytes": len("héllo\n".encode())}
    assert written.untrusted is False
    assert (checkout / "docs" / "guide" / "intro.md").read_text() == "héllo\n"
    read = await _run(runner, "files.read", path="docs/guide/intro.md")
    assert read.output == {"content": "héllo\n"}


async def test_files_list_and_read_results_marked_untrusted(
    runner: BuiltinToolRunner, checkout: Path
) -> None:
    results = {
        "list ok": await _run(runner, "files.list"),
        "list error": await _run(runner, "files.list", path="../x"),
        "read ok": await _run(runner, "files.read", path="README.md"),
        "read error": await _run(runner, "files.read", path="../x"),
        "read input invalid": await _run(runner, "files.read", path="README.md", extra=1),
    }
    assert results["list ok"].output is not None and results["read ok"].output is not None
    assert {name: r.untrusted for name, r in results.items()} == dict.fromkeys(results, True)
    # files.write is the control: workspace only, and not untrusted, success or error.
    assert (await _run(runner, "files.write", path="a.txt", content="x")).untrusted is False
    assert (await _run(runner, "files.write", path="../a.txt", content="x")).untrusted is False


async def test_a_directory_or_missing_file_is_an_error_result(
    runner: BuiltinToolRunner, checkout: Path
) -> None:
    assert _code(await _run(runner, "files.read", path="src")) == "tool.input_invalid"
    assert _code(await _run(runner, "files.read", path="nope.txt")) == "tool.input_invalid"
    assert _code(await _run(runner, "files.write", path="src", content="x")) == (
        "tool.input_invalid"
    )
    assert _code(await _run(runner, "files.list", path="README.md")) == "tool.input_invalid"


def test_checkout_root_is_resolved_once(checkout: Path, tmp_path: Path) -> None:
    # A checkout reached through a link works on the real directory.
    alias = tmp_path / "alias"
    os.symlink(checkout, alias)
    assert BuiltinToolRunner(checkout=alias).workspace.root == checkout.resolve()
