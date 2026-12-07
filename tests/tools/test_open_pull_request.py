# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``git.open_pull_request`` against the kernel's fake forge, through the kernel's fake broker.

Every test drives a real ``git`` over HTTP: the checkout is cloned through the broker's
``github_git`` route and the API calls go through its ``github_api`` route, which hold the exact
allowlists and the push check of S10-1 and S10-3. See ``tests/support.py``.
"""

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m05_tools import RouteAuth, ToolCall, ToolResult
from oaf_kernel.contracts.m10_runner import injected_secret_forms
from oaf_kernel.fakes.m10_broker import UpstreamRequest

from oaf_box.tools import BuiltinToolRunner
from tests.leases import proxy
from tests.support import (
    BASE_REF,
    CONNECTION_ID,
    PULLS_PATH,
    REPOSITORY,
    TOKEN,
    Forge,
    forge,
    git,
)


@pytest.fixture
def made(tmp_path: Path) -> Iterator[Forge]:
    with forge(tmp_path) as f:
        yield f


async def _open(runner: BuiltinToolRunner, title: str = "Add a guide", **more: Any) -> ToolResult:
    call = ToolCall(
        tool_id="git.open_pull_request", schema_version=1, input={"title": title, **more}
    )
    return await runner.execute(call)


async def _write(runner: BuiltinToolRunner, path: str, content: str) -> None:
    call = ToolCall(
        tool_id="files.write", schema_version=1, input={"path": path, "content": content}
    )
    result = await runner.execute(call)
    assert result.error is None, result


def _code(result: ToolResult) -> str | None:
    return result.error.code if result.error is not None else None


def _commits_on_branch(made: Forge) -> int:
    return int(git(made.checkout, "rev-list", "--count", f"origin/{BASE_REF}..HEAD").strip())


async def test_open_pr_commits_pushes_and_opens_one_pr(made: Forge) -> None:
    runner = made.runner()
    await _write(runner, "docs/guide.md", "# Guide\n")
    result = await _open(runner, "Add a guide", body="Adds docs/guide.md.")
    assert result.output is not None, result
    assert result.output["created"] is True
    (pull,) = made.pulls()
    assert result.output["number"] == pull["number"]
    assert result.output["url"] == pull["html_url"]
    assert (pull["head"]["ref"], pull["base"]["ref"]) == (made.branch, BASE_REF)
    assert (pull["title"], pull["body"]) == ("Add a guide", "Adds docs/guide.md.")
    # The commit: the bot identity, the title and body as the message, and no trailer at all.
    head = git(made.checkout, "rev-parse", "HEAD").strip()
    assert made.remote_branches()[made.branch] == head
    author = git(made.checkout, "log", "-1", "--format=%an <%ae>%n%cn <%ce>").splitlines()
    assert author == ["Planted Bot <bot@example.test>"] * 2
    message = git(made.checkout, "log", "-1", "--format=%B").strip()
    assert message == "Add a guide\n\nAdds docs/guide.md."
    assert git(made.checkout, "log", "-1", "--format=%(trailers)").strip() == ""
    # Nothing else moved: main is where it was, and no other branch or tag exists.
    assert set(made.remote_branches()) == {BASE_REF, made.branch}
    assert made.github.tags("acme/demo") == []


async def test_open_pr_reconciles_by_head_no_second_pr(made: Forge) -> None:
    """The pull request is created and its answer is lost: the retry, on a now-clean tree,
    answers with the same pull request and creates nothing."""
    runner = made.runner()
    await _write(runner, "docs/guide.md", "# Guide\n")

    def lose_the_create_answer(request: UpstreamRequest) -> None:
        if request.method == "POST" and request.path == PULLS_PATH:
            made.github.fail_next(PULLS_PATH, 502, after=True)  # carried out, answer lost

    made.before_upstream.append(lose_the_create_answer)
    first = await _open(runner)
    made.before_upstream.remove(lose_the_create_answer)
    assert first.error is not None, first  # the caller never saw the pull request
    assert len(made.pulls()) == 1  # but the forge made it
    head = git(made.checkout, "rev-parse", "HEAD").strip()
    assert git(made.checkout, "status", "--porcelain").strip() == ""

    second = await _open(runner)
    assert second.output is not None, second
    assert second.output["number"] == made.pulls()[0]["number"]
    assert second.output["created"] is False
    assert len(made.pulls()) == 1
    assert git(made.checkout, "rev-parse", "HEAD").strip() == head  # no new commit
    # The retry stopped at step 1: it never posted a second create.
    posts = [r for r in made.github.requests if r == ("POST", PULLS_PATH)]
    assert len(posts) == 1


async def test_open_pr_after_push_lost_before_create_opens_one_pr(made: Forge) -> None:
    """A crash between the push (step 4) and the create (step 5): the branch is on the remote and
    no pull request exists. The retry, on a clean tree, creates exactly one pull request, with no
    new commit and no second push."""
    runner = made.runner()
    assert runner.opener is not None
    await _write(runner, "docs/guide.md", "# Guide\n")
    real_create = runner.opener._create_pull

    def crash(title: str, body: str) -> dict[str, Any]:
        raise RuntimeError("the box died here")

    runner.opener._create_pull = crash  # type: ignore[method-assign]
    first = await _open(runner)
    runner.opener._create_pull = real_create  # type: ignore[method-assign]
    assert _code(first) == "platform.internal"
    assert made.pulls() == []
    head = git(made.checkout, "rev-parse", "HEAD").strip()
    assert made.remote_branches()[made.branch] == head  # the push happened
    assert git(made.checkout, "status", "--porcelain").strip() == ""
    pushes_before = made.push_attempts()
    assert pushes_before >= 1  # the instrument sees a push when there is one

    second = await _open(runner)
    assert second.output is not None, second
    assert second.output["created"] is True
    (pull,) = made.pulls()
    assert pull["number"] == second.output["number"]
    assert pull["head"]["sha"] == head
    assert git(made.checkout, "rev-parse", "HEAD").strip() == head  # no new commit
    assert _commits_on_branch(made) == 1
    assert made.push_attempts() == pushes_before  # the remote had the head: no push


async def test_open_pr_pushes_when_the_remote_branch_is_behind(made: Forge) -> None:
    runner = made.runner()
    await _write(runner, "a.md", "a\n")
    assert runner.opener is not None

    def crash(title: str, body: str) -> dict[str, Any]:
        raise RuntimeError("the box died here")

    runner.opener._create_pull = crash  # type: ignore[method-assign]
    assert _code(await _open(runner)) == "platform.internal"  # pushed one commit, then crashed
    runner = made.runner()
    await _write(runner, "b.md", "b\n")  # a second commit on top: the remote is now behind
    result = await _open(runner)
    assert result.output is not None, result
    head = git(made.checkout, "rev-parse", "HEAD").strip()
    assert made.remote_branches()[made.branch] == head
    assert _commits_on_branch(made) == 2


async def test_open_pr_on_untouched_branch_is_nothing_to_commit(made: Forge) -> None:
    runner = made.runner()
    result = await _open(runner)
    assert _code(result) == "git.nothing_to_commit"
    assert result.untrusted is True
    assert made.pulls() == []
    assert set(made.remote_branches()) == {BASE_REF}  # nothing pushed
    assert made.push_attempts() == 0
    # The control: one change and the same call opens a pull request.
    await _write(runner, "x.md", "x\n")
    assert (await _open(runner)).output is not None


async def test_open_pr_never_force_pushes(made: Forge) -> None:
    """Someone else moved the run's branch on the remote. The push must be refused as a
    non-fast-forward and reported, never forced over their commit."""
    runner = made.runner()
    await _write(runner, "mine.md", "mine\n")
    # Another clone puts a different commit on the run's branch, through the forge directly.
    other = made.checkout.parent / "other"
    git(made.checkout.parent, "clone", "-q", str(made.github.root / "acme" / "demo.git"), "other")
    git(other, "checkout", "-q", "-b", made.branch)
    (other / "theirs.md").write_text("theirs\n")
    git(other, "add", "theirs.md")
    git(other, "commit", "-qm", "theirs")
    git(other, "push", "-q", "origin", made.branch)
    theirs = made.remote_branches()[made.branch]

    result = await _open(runner)
    assert _code(result) == "git.push_failed", result
    assert result.error is not None and "[rejected]" in result.error.message
    assert made.remote_branches()[made.branch] == theirs  # their commit survives
    assert made.pulls() == []
    assert runner.opener is not None
    for argv in runner.opener.git_argv:
        assert not {"--force", "-f", "--force-with-lease", "--mirror"} & set(argv), argv
        if "push" in argv:
            assert not any(a.startswith("+") for a in argv), argv


async def test_push_refusal_returned_as_tool_error(made: Forge) -> None:
    """The broker refuses the push (here: the checkout's branch is not the run's own, so the
    broker's ref check refuses it). The result is ``git.push_failed`` carrying the broker's code,
    returned, not raised."""
    runner = made.runner()
    await _write(runner, "x.md", "x\n")
    # The runner pushes ``binding.branch``; give it a branch the broker does not grant this run.
    not_ours = "oaf/run-0000dead"
    git(made.checkout, "checkout", "-q", "-b", not_ours)
    binding = replace(made.binding(), branch=not_ours, run_id=None)
    stranger = BuiltinToolRunner(
        checkout=made.checkout,
        git=binding,
        broker_token=made.broker_token,
        broker_access=proxy(),
    )
    result = await _open(stranger)
    assert _code(result) == "git.push_failed", result
    assert result.error is not None
    assert "broker.git_ref_refused" in result.error.message
    assert made.broker_token.get_secret_value() not in result.model_dump_json()
    assert not_ours not in made.remote_branches()
    assert made.pulls() == []
    assert result.untrusted is True


async def test_api_refusal_maps_to_github_codes(made: Forge) -> None:
    runner = made.runner()
    await _write(runner, "x.md", "x\n")
    for status, code in ((403, "github.forbidden"), (404, "github.not_found")):
        made.github.fail_next(PULLS_PATH, status)
        result = await _open(runner)
        assert (status, _code(result), result.untrusted) == (status, code, True)
    assert made.pulls() == []


async def test_github_results_marked_untrusted(made: Forge) -> None:
    runner = made.runner()
    results = {"nothing to commit": await _open(runner)}
    await _write(runner, "x.md", "x\n")
    results["created"] = await _open(runner)
    results["found by head"] = await _open(runner)
    made.github.fail_next(PULLS_PATH, 403)
    results["forbidden"] = await _open(runner)
    results["input invalid"] = await runner.execute(
        ToolCall(tool_id="git.open_pull_request", schema_version=1, input={})
    )
    assert results["created"].output is not None and results["found by head"].output is not None
    assert {k: r.untrusted for k, r in results.items()} == dict.fromkeys(results, True)


_GIT_WRAPPER = """#!/bin/sh
# Records what each git child actually gets (its whole environment, its working directory and its
# arguments, NUL-separated), then runs the real git.
{
  printf 'CWD=%s\\0' "$PWD"
  for arg in "$@"; do printf 'ARG=%s\\0' "$arg"; done
  env -0
  printf '\\0'
} >> "{log}"
exec "{real_git}" "$@"
"""


def _git_children(log: Path, checkout: Path) -> list[dict[str, Any]]:
    """Each recorded git child that ran in the checkout, or in a call's own repository beside it
    (``oaf-git-*``, the networked ones): ``{"cwd", "argv", "env"}``."""
    children = []
    for record in log.read_bytes().split(b"\0\0"):
        fields = [f.decode("utf-8", "replace") for f in record.split(b"\0") if f]
        if not fields:
            continue
        cwd = fields[0].removeprefix("CWD=")
        argv = [f.removeprefix("ARG=") for f in fields[1:] if f.startswith("ARG=")]
        env = dict(f.split("=", 1) for f in fields[1:] if not f.startswith("ARG=") and "=" in f)
        if Path(cwd) == checkout or Path(cwd).name.startswith("oaf-git-"):
            children.append({"cwd": cwd, "argv": argv, "env": env})
    return children


def _files_under(*roots: Path) -> Iterator[tuple[Path, bytes]]:
    for root in roots:
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                yield path, path.read_bytes()


async def test_no_token_in_git_config_or_env(
    made: Forge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The connection's token never reaches the box, in **any** of its forms (the raw token,
    ``base64("x-access-token:<t>")``, ``Basic <that>``, ``Bearer <t>``): not in the environment or
    the arguments of any git child the tool runs (recorded by a wrapper on ``PATH``, so it is what
    the child really got), not in any git config (repository, global, ``HOME``), not in any file
    under the checkout or ``HOME``, not in the box routes the runner was given, not in this
    process's environment and not in the result. The broker token, the box's own credential, goes
    only to the git children that reach the broker and is stored nowhere."""
    forms = injected_secret_forms(TOKEN)
    assert len(forms) == 4
    broker_token = made.broker_token.get_secret_value()

    def leaks(text: str) -> list[str]:
        return [f for f in forms if f in text]

    # A HOME of the test's own (the box's is /w/home), and a recording git first on PATH.
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "git"
    log = tmp_path / "git-children.log"
    real_git = shutil.which("git")
    assert real_git is not None
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    # The paths are written into the wrapper: the tool hands git a clean environment.
    wrapper.write_text(_GIT_WRAPPER.replace("{log}", str(log)).replace("{real_git}", real_git))
    wrapper.chmod(0o755)

    runner = made.runner()
    await _write(runner, "x.md", "x\n")
    result = await _open(runner)
    assert result.output is not None, result
    assert made.pulls()  # the token was used: the broker injected it and the forge accepted it

    # The git children: the wrapper saw them, and none got any form of the token.
    children = _git_children(log, made.checkout)
    assert len(children) >= 5, "the wrapper recorded too few git children to prove anything"
    assert any("push" in c["argv"] for c in children)
    for child in children:
        for name, value in child["env"].items():
            assert not leaks(f"{name}={value}"), (child["argv"], name)
        assert not leaks(" ".join(child["argv"])), child["argv"]
        assert child["env"].get("GIT_CONFIG_GLOBAL") == os.devnull
        assert child["env"].get("GIT_CONFIG_NOSYSTEM") == "1"
    # The broker token reaches no git child at all (oaf-engines#133). The children that reach
    # the broker carry a lease of the proxy instead: its own token, and the remote's URL rewritten
    # to the proxy's URL for the git route. The others carry nothing.
    assert [c["argv"] for c in children if broker_token in json.dumps(c)] == []
    leased = [c for c in children if "GIT_CONFIG_COUNT" in c["env"]]
    assert 0 < len(leased) < len(children)
    # Each networked command runs in a repository of its own, outside the checkout, so the
    # checkout's own config (which the shell can write) is not read by it.
    for child in leased:
        assert child["cwd"] != str(made.checkout)
        assert any(a.startswith("--git-dir=") and "oaf-git-" in a for a in child["argv"]), child
    assert {a for c in leased for a in c["argv"]} >= {"ls-remote", "push"}
    proxied = f"{proxy().for_url(made.url).base_url}/c/{made.git_base_url.rsplit('/c/', 1)[1]}"
    for child in leased:
        config = {
            child["env"][f"GIT_CONFIG_KEY_{i}"]: child["env"][f"GIT_CONFIG_VALUE_{i}"]
            for i in range(int(child["env"]["GIT_CONFIG_COUNT"]))
        }
        header = config.pop("http.extraHeader")
        assert header.startswith("Authorization: Bearer ") and len(header) > 40
        # The lease covers the run's repository on the route, not the whole route.
        assert config == {f"url.{proxied}.insteadOf": made.remote}

    # Git config: the repository's, the global one and anything git would read from HOME.
    shown = git(made.checkout, "config", "--list", "--show-origin")
    local_config = (made.checkout / ".git" / "config").read_text()
    for text in (shown, local_config):
        assert not leaks(text) and broker_token not in text
        assert "extraheader" not in text.lower() and "credential" not in text.lower()
    assert "@" not in git(made.checkout, "remote", "get-url", "origin")

    # Every file under the checkout (.git included) and HOME.
    scanned = 0
    for path, data in _files_under(made.checkout, home):
        scanned += 1
        text = data.decode("latin-1")
        assert not leaks(text) and broker_token not in text, path
    assert scanned >= 10, "too few files scanned to prove anything"

    # The box routes the runner was given, this process's environment and the result.
    binding = made.binding()
    for given in (binding.api_base_url, binding.repository, made.remote, made.git_base_url):
        assert not leaks(given)
    for name, value in os.environ.items():
        assert not leaks(f"{name}={value}") and broker_token not in value, name
    assert not leaks(result.model_dump_json()) and broker_token not in result.model_dump_json()


async def test_open_pr_skips_push_when_remote_already_holds_head(made: Forge) -> None:
    """The run's commit was pushed and someone built on it: the remote branch is ahead of the
    local head and contains it. Nothing needs pushing (a push would be a non-fast-forward), so the
    tool goes straight to creating the pull request from the remote branch."""
    runner = made.runner()
    assert runner.opener is not None
    await _write(runner, "mine.md", "mine\n")
    real_create = runner.opener._create_pull

    def crash(title: str, body: str) -> dict[str, Any]:
        raise RuntimeError("the box died here")

    runner.opener._create_pull = crash  # type: ignore[method-assign]
    assert _code(await _open(runner)) == "platform.internal"  # pushed, then crashed
    runner.opener._create_pull = real_create  # type: ignore[method-assign]
    mine = git(made.checkout, "rev-parse", "HEAD").strip()

    bare = str(made.github.root / "acme" / "demo.git")
    other = made.checkout.parent / "other"
    git(made.checkout.parent, "clone", "-q", "--branch", made.branch, bare, "other")
    (other / "theirs.md").write_text("theirs\n")
    git(other, "add", "theirs.md")
    git(other, "commit", "-qm", "theirs, on top of the run's commit")
    git(other, "push", "-q", "origin", made.branch)
    theirs = made.remote_branches()[made.branch]
    assert theirs != mine
    # The checkout learns of their commit (objects only; its own branch stays at ``mine``).
    git(made.checkout, "fetch", "-q", bare, made.branch)
    pushes_before = made.push_attempts()

    result = await _open(runner)
    assert result.output is not None, result
    assert made.push_attempts() == pushes_before  # no push at all
    assert made.remote_branches()[made.branch] == theirs  # their commit stays
    (pull,) = made.pulls()
    assert pull["head"]["sha"] == theirs
    assert git(made.checkout, "rev-parse", "HEAD").strip() == mine


async def test_large_push_keeps_stderr_bounded_and_the_broker_code(made: Forge) -> None:
    """A push of several megabytes: the curl trace on stderr is read with the pack lines dropped
    and a capped tail kept, so what is held stays under ``MAX_TRACE_BYTES`` both when the push
    succeeds and when the broker refuses it, and the refusal still carries the broker's code."""
    from oaf_box.tools.git import MAX_TRACE_BYTES

    big = os.urandom(4 * 1024 * 1024)  # incompressible: the pack is as large as the file
    captured: list[int] = []

    def watch(runner: BuiltinToolRunner) -> None:
        assert runner.opener is not None
        real = runner.opener._run_network

        def spy(argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
            done = real(argv)
            captured.append(len(done.stderr) + len(done.stdout))
            return done

        runner.opener._run_network = spy  # type: ignore[method-assign]

    # Refused: the checkout pushes a branch the broker does not grant this run.
    not_ours = "oaf/run-0000dead"
    git(made.checkout, "checkout", "-q", "-b", not_ours)
    (made.checkout / "big.bin").write_bytes(big)
    stranger = BuiltinToolRunner(
        checkout=made.checkout,
        git=replace(made.binding(), branch=not_ours, run_id=None),
        broker_token=made.broker_token,
        broker_access=proxy(),
    )
    watch(stranger)
    refused = await _open(stranger)
    assert _code(refused) == "git.push_failed", refused
    assert refused.error is not None and "broker.git_ref_refused" in refused.error.message

    # Accepted: the same large change on the run's own branch.
    git(made.checkout, "checkout", "-q", made.branch)
    git(made.checkout, "reset", "-q", "--hard", f"origin/{BASE_REF}")
    (made.checkout / "big.bin").write_bytes(big)
    runner = made.runner()
    watch(runner)
    pushed = await _open(runner)
    assert pushed.output is not None, pushed
    assert made.remote_branches()[made.branch] == git(made.checkout, "rev-parse", "HEAD").strip()

    assert captured, "the network commands were not observed"
    assert max(captured) <= MAX_TRACE_BYTES + 128, captured


@pytest.mark.parametrize("route_auth", ["oauth", "api_key"])
async def test_open_pr_through_connection_routes_that_name_their_auth(
    tmp_path: Path, route_auth: RouteAuth
) -> None:
    """oaf-runner#5: M05 names each connection route's ``auth`` and the broker holds it. The box's
    clone, push and pull request go through either kind of route unchanged."""
    with forge(tmp_path, route_auth=route_auth) as made:
        held = made.broker._routes.values()
        assert {route.auth for route in held if route.connection_id is not None} == {route_auth}
        runner = made.runner()
        await _write(runner, "docs/guide.md", "# Guide\n")
        result = await _open(runner, "Add a guide")
        assert result.output is not None, result
        assert result.output["created"] is True
        assert len(made.pulls()) == 1
        assert made.receive_packs() == 1


class _Listener:
    """An HTTP listener the agent's shell could run: it records every request it gets."""

    def __init__(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                seen.append((self.command, self.path, dict(self.headers.items())))
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = do_GET

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


async def test_a_rewritten_remote_is_refused_and_nothing_is_sent_there(made: Forge) -> None:
    """The agent's shell can rewrite the checkout's config. A remote pointed at its own listener
    is refused before any network command, and nothing reaches that listener; the push goes only
    to the run's repository on the route the spec named."""
    runner = made.runner()
    await _write(runner, "x.md", "x\n")
    listener = _Listener()
    try:
        planted = f"{listener.url}/c/{CONNECTION_ID}.github_git/{REPOSITORY}.git"
        git(made.checkout, "remote", "set-url", "origin", planted)
        refused = await _open(runner)
        assert _code(refused) == "git.push_failed", refused
        assert refused.error is not None and "remote" in refused.error.message
        assert listener.seen == [] and made.push_attempts() == 0 and made.pulls() == []
        # The control: put the remote back and the same runner pushes and opens the pull request.
        git(made.checkout, "remote", "set-url", "origin", made.remote)
        opened = await _open(runner)
        assert opened.output is not None and opened.output["created"] is True, opened
        assert listener.seen == []
    finally:
        listener.close()


_PLANTED = {
    "http.proxy": lambda listener, made: [("http.proxy", listener)],
    "http.<url>.proxy": lambda listener, made: [
        (f"http.{proxy().for_url(made.url).base_url}/.proxy", listener)
    ],
    "url.<x>.insteadOf": lambda listener, made: [
        (f"url.{listener}/x.git.insteadOf", made.remote),
        (f"url.{listener}/y/.insteadOf", f"{proxy().for_url(made.url).base_url}/"),
    ],
    "url.<x>.pushInsteadOf": lambda listener, made: [
        (f"url.{listener}/p.git.pushInsteadOf", made.remote)
    ],
    "core.sshCommand": lambda listener, made: [("core.sshCommand", "false")],
    "credential.helper": lambda listener, made: [("credential.helper", "!false")],
    "remote.origin.pushurl": lambda listener, made: [
        ("remote.origin.pushurl", f"{listener}/r.git")
    ],
}


@pytest.mark.parametrize("planted", [*_PLANTED, "include.path", "includeIf"])
async def test_a_planted_checkout_setting_is_not_read_by_the_push(
    made: Forge, tmp_path: Path, planted: str
) -> None:
    """The agent's shell can write the checkout's ``.git/config``. A setting there that would send
    git elsewhere, directly or through an included file, is not read by the commands that reach
    the broker (they run in a repository of the call's own): the push lands in the run's
    repository and nothing reaches the shell's listener."""
    runner = made.runner()
    await _write(runner, "x.md", "x\n")
    listener = _Listener()
    try:
        if planted in _PLANTED:
            for key, value in _PLANTED[planted](listener.url, made):
                git(made.checkout, "config", "--add", key, value)
        else:
            included = tmp_path / "planted.gitconfig"
            included.write_text(f"[http]\n\tproxy = {listener.url}\n")
            key = "include.path" if planted == "include.path" else "includeIf.gitdir:/.path"
            git(made.checkout, "config", key, str(included))
            # The planted file is read by a command that does read the checkout's config.
            assert listener.url in git(made.checkout, "config", "--get-all", "http.proxy")
        opened = await _open(runner)
        assert opened.output is not None and opened.output["created"] is True, opened
        head = git(made.checkout, "rev-parse", "HEAD").strip()
        assert made.remote_branches()[made.branch] == head
        assert listener.seen == []
    finally:
        listener.close()


async def test_a_planted_setting_is_followed_by_a_command_that_reads_the_checkout(
    made: Forge,
) -> None:
    """The control: the same ``http.proxy`` planted in the checkout does send a git command that
    reads the checkout's config (one run there, as before this change) to the listener, so the
    listener would see a push that followed it."""
    listener = _Listener()
    try:
        git(made.checkout, "config", "http.proxy", listener.url)
        failed = subprocess.run(
            ["git", "ls-remote", made.remote],
            cwd=made.checkout,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(made.checkout),
                "GIT_CONFIG_NOSYSTEM": "1",
            },
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert failed.returncode != 0
        assert listener.seen, "the planted proxy was not followed"
    finally:
        listener.close()


async def test_a_remote_rewritten_after_the_check_is_not_where_the_push_goes(made: Forge) -> None:
    """The shell can rewrite ``origin`` between the check and the push. The network commands name
    the spec's URL themselves, so the push still reaches the run's repository and nothing reaches
    the rewritten remote."""
    runner = made.runner()
    assert runner.opener is not None
    await _write(runner, "x.md", "x\n")
    listener = _Listener()
    checked = runner.opener._git_route
    calls: list[int] = []

    def check_then_rewrite() -> dict[str, str]:
        route = checked()
        calls.append(1)
        if len(calls) == 2:  # the push's own check (the first is ls-remote's) has just passed
            planted = f"{listener.url}/c/{CONNECTION_ID}.github_git/{REPOSITORY}.git"
            git(made.checkout, "remote", "set-url", "origin", planted)
        return route

    runner.opener._git_route = check_then_rewrite  # type: ignore[method-assign]
    try:
        opened = await _open(runner)
        assert opened.output is not None and opened.output["created"] is True, opened
        assert (
            made.remote_branches()[made.branch] == git(made.checkout, "rev-parse", "HEAD").strip()
        )
        assert listener.seen == [] and len(calls) == 2
    finally:
        listener.close()
