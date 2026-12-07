# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``files.save_artifact``: a workspace file stored as a run file, in the agent's process."""

import os

import pytest

from oaf_box.agent.errors import BoxStop, Refused, Unreachable
from oaf_box.builtin import files
from oaf_box.builtin._route import Failure
from oaf_box.library.runner import MAX_ARTIFACT_BYTES, MAX_CONTENT_BYTES
from tests.builtin.conftest import ARTIFACT_BODY, ARTIFACT_PATH, Box


async def test_a_workspace_file_is_stored_as_a_run_file(box: Box) -> None:
    result = await box.call(
        "files.save_artifact",
        {"path": ARTIFACT_PATH, "name": "weekly.md", "content_type": "text/markdown"},
    )
    assert result.error is None and result.output is not None, result.error
    assert result.output == {
        "file_id": "fil_" + "0" * 31 + "1",
        "name": "weekly.md",
        "content_type": "text/markdown",
        "size": len(ARTIFACT_BODY),
    }
    assert box.artifacts.saved == [("weekly.md", "text/markdown", ARTIFACT_BODY)]
    # Defaults: the file's own name and a generic type.
    again = await box.call("files.save_artifact", {"path": ARTIFACT_PATH})
    assert again.output is not None
    assert (again.output["name"], again.output["content_type"]) == (
        ARTIFACT_PATH,
        "application/octet-stream",
    )


async def test_a_path_outside_the_workspace_is_refused_and_nothing_is_stored(
    box: Box, tmp_path: os.PathLike[str]
) -> None:
    workspace = box.runner._workspace
    outside = os.path.join(str(tmp_path), "secret.txt")
    with open(outside, "w") as handle:
        handle.write("not the workspace's")
    os.symlink(outside, os.path.join(str(workspace), "link.txt"))
    os.makedirs(os.path.join(str(workspace), ".git"), exist_ok=True)
    with open(os.path.join(str(workspace), ".git", "config"), "w") as handle:
        handle.write("[core]\n")
    for path in ("../secret.txt", outside, "link.txt", ".git/config"):
        result = await box.call("files.save_artifact", {"path": path})
        assert result.error is not None, path
        assert result.error.code == "tool.path_outside_workspace", (path, result.error)
    assert box.artifacts.saved == []


async def test_a_file_too_large_or_not_regular_is_refused(box: Box) -> None:
    workspace = str(box.runner._workspace)
    with open(os.path.join(workspace, "big.bin"), "wb") as handle:
        handle.truncate(MAX_ARTIFACT_BYTES + 1)
    os.mkdir(os.path.join(workspace, "dir"))
    big = await box.call("files.save_artifact", {"path": "big.bin"})
    assert big.error is not None and big.error.code == "tool.file_too_large"
    for path in ("dir", "missing.txt"):
        result = await box.call("files.save_artifact", {"path": path})
        assert result.error is not None and result.error.code == "tool.input_invalid", path
    assert box.artifacts.saved == []


async def test_the_platforms_refusal_is_a_result_and_a_stop_is_raised(box: Box) -> None:
    box.artifacts.refusal = Refused("file.too_large", status=413)
    refused = await box.call("files.save_artifact", {"path": ARTIFACT_PATH})
    assert refused.error is not None and refused.error.code == "file.too_large"
    # The kernel admits this code only with ``outcome_unknown``, and a refusal is a known outcome.
    box.artifacts.refusal = Refused("tool.outcome_unknown", status=409)
    odd = await box.call("files.save_artifact", {"path": ARTIFACT_PATH})
    assert odd.error is not None and odd.error.code == "platform.internal"
    box.artifacts.refusal = Unreachable(503, "down")
    lost = await box.call("files.save_artifact", {"path": ARTIFACT_PATH})
    assert lost.error is not None and lost.error.code == "platform.unavailable"
    box.artifacts.refusal = BoxStop("stale fencing")
    with pytest.raises(BoxStop):
        await box.call("files.save_artifact", {"path": ARTIFACT_PATH})


async def test_without_a_store_it_is_unavailable(box: Box) -> None:
    box.runner._artifacts = None
    result = await box.call("files.save_artifact", {"path": ARTIFACT_PATH})
    assert result.error is not None and result.error.code == "platform.unavailable"


async def test_it_never_runs_as_package_code(box: Box) -> None:
    """The child process would hold no credential: the entry point refuses if ever started, and
    the runner never starts it (a child's run would leave the store untouched and fail)."""
    with pytest.raises(Failure) as raised:
        files.save_artifact({"path": ARTIFACT_PATH})
    assert raised.value.oaf_error_code == "platform.unavailable"
    result = await box.call("files.save_artifact", {"path": ARTIFACT_PATH})
    assert result.error is None and len(box.artifacts.saved) == 1


# --- content given directly (OpenAgenticFramework#740) ------------------------------------------
# An agent with no checkout has no workspace file to name, so ``files.save_artifact@2`` also takes
# the text itself. The minimal engine's runs without a ``git`` setting depend on this.

CSV = 'Rank,Company,Revenue\n1,Amazon,"$638,000"\n2,Apple,"$391,000"\n'


def test_the_package_declares_schema_version_2_with_content() -> None:
    """The descriptor change is a new schema version in a new package version (``released.py``)."""
    from oaf_kernel.packages.manifest import semver_key

    from oaf_box.builtin import build
    from oaf_box.library import BoxPlatform
    from tests.builtin.conftest import TOOL_VERSIONS

    manifest = build.manifest(arch=BoxPlatform.current().arch)
    # Shipped in 0.1.2; a later package version keeps it.
    assert semver_key(manifest["version"]) >= semver_key("0.1.2")
    assert TOOL_VERSIONS["files.save_artifact"] == 2
    (tool,) = [t for t in manifest["tools"] if t["name"] == "files.save_artifact"]
    schema = tool["input_schema"]
    assert schema["required"] == []
    assert schema["properties"]["content"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 1048576,
        "description": (
            "The text to store, in place of path: for a file the agent made itself, such as a CSV "
            "it built. At most 1 MiB as UTF-8. Give exactly one of path and content; with content, "
            "name is required and content_type must be a text type (text/plain when left out)."
        ),
    }


async def test_content_is_stored_as_a_run_file(box: Box) -> None:
    result = await box.call(
        "files.save_artifact", {"content": CSV, "name": "table.csv", "content_type": "text/csv"}
    )
    assert result.error is None and result.output is not None, result.error
    assert result.output == {
        "file_id": "fil_" + "0" * 31 + "1",
        "name": "table.csv",
        "content_type": "text/csv",
        "size": len(CSV.encode()),
    }
    assert box.artifacts.saved == [("table.csv", "text/csv", CSV.encode())]
    # A receipt for the tenant's own text, not outside content.
    assert result.untrusted is False


async def test_content_defaults_to_text_plain(box: Box) -> None:
    result = await box.call("files.save_artifact", {"content": "héllo\n", "name": "note.txt"})
    assert result.output is not None, result.error
    assert box.artifacts.saved == [("note.txt", "text/plain", "héllo\n".encode())]


async def test_content_admits_the_text_types_only(box: Box) -> None:
    admitted = (
        "text/csv",
        "text/markdown",
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-ndjson",
        "application/ld+json",
        "application/atom+xml",
    )
    for content_type in admitted:
        ok = await box.call(
            "files.save_artifact", {"content": "x", "name": "f", "content_type": content_type}
        )
        assert ok.error is None, (content_type, ok.error)
    stored = len(box.artifacts.saved)
    assert stored == len(admitted)
    for content_type in ("application/octet-stream", "application/pdf", "image/png", "video/mp4"):
        refused = await box.call(
            "files.save_artifact", {"content": "x", "name": "f", "content_type": content_type}
        )
        assert refused.error is not None, content_type
        assert refused.error.code == "tool.input_invalid", (content_type, refused.error)
        assert refused.error.message == "content is text: give a text content_type", content_type
    assert len(box.artifacts.saved) == stored


async def test_exactly_one_of_path_and_content(box: Box) -> None:
    ok = await box.call("files.save_artifact", {"content": CSV, "name": "table.csv"})
    assert ok.error is None
    both = await box.call(
        "files.save_artifact", {"path": ARTIFACT_PATH, "content": CSV, "name": "table.csv"}
    )
    neither = await box.call("files.save_artifact", {"name": "table.csv"})
    for result in (both, neither):
        assert result.error is not None
        assert result.error.code == "tool.input_invalid"
        assert result.error.message == "give exactly one of path and content"
    assert len(box.artifacts.saved) == 1


async def test_content_needs_a_name(box: Box) -> None:
    ok = await box.call("files.save_artifact", {"content": CSV, "name": "table.csv"})
    assert ok.error is None
    nameless = await box.call("files.save_artifact", {"content": CSV})
    assert nameless.error is not None and nameless.error.code == "tool.input_invalid"
    assert nameless.error.message == "content needs a name"
    assert len(box.artifacts.saved) == 1


async def test_content_over_1_mib_of_utf8_is_refused(box: Box) -> None:
    """The cap is on the bytes stored: 2-byte characters under the schema's character limit are
    still over it."""
    at_cap = "a" * MAX_CONTENT_BYTES
    ok = await box.call("files.save_artifact", {"content": at_cap, "name": "a.txt"})
    assert ok.error is None, ok.error
    wide = "é" * (MAX_CONTENT_BYTES // 2 + 1)  # under maxLength in characters, over in bytes
    assert len(wide) <= MAX_CONTENT_BYTES < len(wide.encode())
    big = await box.call("files.save_artifact", {"content": wide, "name": "b.txt"})
    assert big.error is not None and big.error.code == "tool.file_too_large"
    assert big.error.message == "files.save_artifact stores at most 1048576 bytes of content"
    assert len(box.artifacts.saved) == 1


async def test_content_that_is_not_valid_text_is_refused(box: Box) -> None:
    """JSON can carry a lone surrogate (``"\\ud800"``); UTF-8 cannot. A result, never a crash."""
    result = await box.call("files.save_artifact", {"content": "a\ud800b", "name": "x.txt"})
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert result.error.message == "content is not valid text"
    assert box.artifacts.saved == []
