# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``BuiltinToolRunner`` itself: the catalogue, lookup, schema checks and ``GitBinding``."""

from pathlib import Path

import pytest
from oaf_kernel.contracts.m05_tools import BUILTIN_TOOL_IDS, ToolCall
from oaf_kernel.contracts.m07_engines import BoxRoute, Checkout
from pydantic import SecretStr

from oaf_box.tools import BUILTIN_TOOLS, BuiltinToolRunner, GitBinding
from tests.leases import proxy


def test_catalogue_is_the_six_builtin_tools_of_s10_2_and_s30_5() -> None:
    assert tuple(d.tool_id for d in BUILTIN_TOOLS) == BUILTIN_TOOL_IDS
    rows = {d.tool_id: (d.effect, d.connection_kind, d.schema_version) for d in BUILTIN_TOOLS}
    assert rows == {
        "files.list": ("read", None, 1),
        "files.read": ("read", None, 1),
        "files.write": ("read", None, 1),
        "git.open_pull_request": ("write_act", "github_token", 1),
        "github.get_pull_request_files": ("read", "github_token", 1),
        "github.post_pull_request_review": ("write_act", "github_token", 1),
    }
    for d in BUILTIN_TOOLS:
        assert d.source == "builtin" and (d.package, d.identity_digest) == (None, None)
        assert d.input_schema["additionalProperties"] is False
        assert d.output_schema["additionalProperties"] is False


async def test_unknown_tool_version_and_input_are_error_results(tmp_path: Path) -> None:
    runner = BuiltinToolRunner(checkout=tmp_path)
    git_call = ToolCall(tool_id="git.open_pull_request", schema_version=1, input={"title": "x"})
    cases: list[tuple[ToolCall, str]] = [
        (ToolCall(tool_id="shell.run", schema_version=1), "tool.not_found"),
        (
            ToolCall(tool_id="files.read", schema_version=2, input={"path": "a"}),
            "tool.version_not_found",
        ),
        (ToolCall(tool_id="files.read", schema_version=1, input={}), "tool.input_invalid"),
        (ToolCall(tool_id="files.read", schema_version=1, input={"path": 7}), "tool.input_invalid"),
        # No git binding in this run: the tool is not available.
        (git_call, "tool.not_found"),
    ]
    for call, code in cases:
        result = await runner.execute(call)
        assert (call.tool_id, result.error and result.error.code) == (call.tool_id, code)


async def test_output_is_validated_against_the_descriptor(tmp_path: Path) -> None:
    runner = BuiltinToolRunner(checkout=tmp_path)
    runner._handlers["files.list"] = lambda given: {"paths": "not a list", "truncated": False}
    result = await runner.execute(ToolCall(tool_id="files.list", schema_version=1))
    assert result.error is not None and result.error.code == "tool.output_invalid"
    assert result.untrusted is True


def _routes(base: str) -> list[BoxRoute]:
    return [
        BoxRoute(
            route="con_1.github_api", base_url=f"{base}/c/con_1.github_api", connection_id="con_1"
        ),
        BoxRoute(
            route="con_1.github_git", base_url=f"{base}/c/con_1.github_git", connection_id="con_1"
        ),
    ]


def test_git_binding_from_run_spec() -> None:
    base = "http://broker:8080"
    checkout = Checkout(
        path="/w/repo",
        remote=f"{base}/c/con_1.github_git/acme/demo.git",
        ref="main",
        branch="oaf/run-0123abcd",
    )
    binding = GitBinding.from_run_spec(checkout, _routes(base), author_name="Bot")
    assert binding == GitBinding(
        repository="acme/demo",
        base_ref="main",
        branch="oaf/run-0123abcd",
        api_base_url=f"{base}/c/con_1.github_api",
        git_base_url=f"{base}/c/con_1.github_git",
        author_name="Bot",
    )
    with pytest.raises(ValueError):
        GitBinding.from_run_spec(checkout.model_copy(update={"branch": None}), _routes(base))
    with pytest.raises(ValueError):  # a remote under no github_git route
        GitBinding.from_run_spec(
            checkout.model_copy(update={"remote": "http://elsewhere/acme/demo.git"}),
            _routes(base),
        )
    with pytest.raises(ValueError):  # a repository that is not one owner/name
        GitBinding.from_run_spec(
            checkout.model_copy(update={"remote": f"{base}/c/con_1.github_git/a/b/c.git"}),
            _routes(base),
        )


def test_git_binding_refuses_a_branch_outside_oaf() -> None:
    for branch in ("main", "oaf/../main", "refs/heads/oaf/x"):
        with pytest.raises(ValueError):
            GitBinding(
                repository="acme/demo",
                base_ref="main",
                branch=branch,
                api_base_url="http://b",
                git_base_url="http://b/c/g",
            )


def test_runner_repr_holds_no_broker_token(tmp_path: Path) -> None:
    token = "broker-token-planted-71aa"
    binding = GitBinding(
        repository="acme/demo",
        base_ref="main",
        branch="oaf/run-0123abcd",
        api_base_url="http://b",
        git_base_url="http://b/c/g",
    )
    runner = BuiltinToolRunner(
        checkout=tmp_path, git=binding, broker_token=SecretStr(token), broker_access=proxy()
    )
    assert token not in repr(runner.opener) and token not in repr(runner)


def test_git_binding_carries_the_run_id_only_for_its_own_branch() -> None:
    """``run_id`` (the review tool's marker) and ``branch`` can never name different runs."""
    base = "http://broker:8080"
    run_id = "run_" + "0123456789abcdef" * 2
    branch = "oaf/run-" + "0123456789abcdef" * 2
    checkout = Checkout(
        path="/w/repo", remote=f"{base}/c/con_1.github_git/acme/demo.git", ref="main", branch=branch
    )
    binding = GitBinding.from_run_spec(checkout, _routes(base), run_id=run_id)
    assert (binding.run_id, binding.branch) == (run_id, branch)
    for wrong in ("run_" + "f" * 32, "run_123", "0123456789abcdef" * 2):
        with pytest.raises(ValueError):
            GitBinding.from_run_spec(checkout, _routes(base), run_id=wrong)


@pytest.mark.parametrize(
    "git_base_url",
    [
        "",
        "http://b",  # no route
        "http://b/c/g/",  # a trailing slash
        "http://user@b/c/g",  # user information
        "ftp://b/c/g",
        "http://b/c/g/acme/demo.git",  # a repository, not a route
    ],
)
def test_git_binding_takes_only_a_route_base_url(git_base_url: str) -> None:
    """The push target is built from ``git_base_url``, so only a broker route's base URL is
    accepted: ``http(s)://host/.../c/<route>``."""
    with pytest.raises(ValueError, match="git_base_url"):
        GitBinding(
            repository="acme/demo",
            base_ref="main",
            branch="oaf/run-0123abcd",
            api_base_url="http://b",
            git_base_url=git_base_url,
        )
