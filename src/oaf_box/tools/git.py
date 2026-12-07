# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``git.open_pull_request``: commit, push and open a pull request as one call (M05 slice 2).

The five steps, in the contract's order, so a retry after a lost answer or a crash reconciles to the
one pull request instead of failing or opening a second:

1. ``GET /repos/{repository}/pulls?head=<owner>:<branch>&state=open`` on the ``github_api`` route;
   an open pull request from the run's branch is returned as it is, and nothing else happens.
2. Only if the working tree is dirty, commit every change on the run's branch (the bot identity of
   ``GitBinding``; no trailer of any kind).
3. If the branch has no commit beyond ``base_ref``: ``git.nothing_to_commit``.
4. If the remote branch is missing or is not at the local head, push the run's branch on the
   ``github_git`` route: an explicit ``refs/heads/<branch>:refs/heads/<branch>`` refspec, never
   ``--force`` and never a ``+`` refspec. A refused or failed push is ``git.push_failed``, and its
   message carries the broker's refusal code when the broker gave one.
5. ``POST /repos/{repository}/pulls`` from the run's branch to ``base_ref``.

**No credential is ever held here.** Both routes go through the broker, which injects the
connection's secret on the way out (6.3 way 1, "brokered"). The API calls run in this process with
the broker token. **A git command never gets the broker token** (oaf-engines#133): each networked
one runs inside a lease of ``broker_access`` (``oaf_box.broker_access``) on the ``github_git``
route alone. Its token goes in the ``Authorization`` header, and an ``insteadOf`` rewrite sends the
route's URL to the lease's URL. Both are given through ``GIT_CONFIG_COUNT`` in that child's
environment, so nothing is written to any git config file, the remote URL carries no user
information, and this process's own environment is never changed. In an engine box the lease is the
harness's ``BrokerProxy``: a token good for that route until the command ends.

**Where a push goes comes from the spec, never from the checkout.** The agent's shell can rewrite
``.git/config``. So the route and the repository are the ``GitBinding``'s, the network commands
name ``<git_base_url>/<repository>.git`` themselves rather than ``origin``, and a checkout whose
``origin`` says anything else is refused (``git.push_failed``) before any network command. The
proxy forwards only to the broker it was built for. A rewrite rule planted in the repository's
config can still send git somewhere else, but what it carries there is the lease token, never the
broker token.
"""

import os
import re
import subprocess
import tempfile
import threading
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from oaf_kernel.contracts.m05_tools import check_repository
from oaf_kernel.contracts.m07_engines import BoxRoute, Checkout, run_branch
from oaf_kernel.errors import ApiError, UnknownErrorCode, assert_known_code
from pydantic import SecretStr

from oaf_box.broker_access import BrokerAccess, Lease
from oaf_box.tools.errors import ToolFailure

__all__ = [
    "DEFAULT_AUTHOR_EMAIL",
    "DEFAULT_AUTHOR_NAME",
    "GitBinding",
    "PullRequestOpener",
    "api_client",
    "api_failure",
]

DEFAULT_AUTHOR_NAME = "OAF agent"
DEFAULT_AUTHOR_EMAIL = "agent@openagenticframework.invalid"

_GIT_TIMEOUT_S = 300.0
_API_TIMEOUT_S = 30.0
_MESSAGE_CHARS = 500
_BROKER_CODE = re.compile(r"\bbroker\.[a-z_]+\b")
_HTTP_STATUS = re.compile(r"returned error: (\d{3})")
_POST_BUFFER_BYTES = 512 * 1024 * 1024
#: How much of a network git command's stderr (its curl trace, pack lines dropped) is kept.
MAX_TRACE_BYTES = 64 * 1024
_SEND_DATA = "=> Send data"
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
#: A route's base URL: ``http(s)://host[:port]/…/c/<route>``, no user information, no trailing
#: slash.
_GIT_ROUTE_BASE = re.compile(r"https?://[^/@\s]+(?:/[^/\s]+)*/c/[^/\s?#]+")


@dataclass(frozen=True)
class GitBinding:
    """What ``git.open_pull_request`` needs to know about the run's repository.

    ``repository`` is the connection's ``owner/name``; ``base_ref`` the branch the run started from
    and the pull request's base; ``branch`` the run's own branch (``run_branch(run_id)``, the only
    ref the broker lets the run push); ``api_base_url`` the ``github_api`` box route's base URL and
    ``git_base_url`` the ``github_git`` one's, ending ``/c/<route>``. Both come from the run's spec,
    never from the checkout: the agent's shell can rewrite the checkout's config, so a push goes to
    ``<git_base_url>/<repository>.git`` and is refused when the checkout's remote says otherwise.
    ``author_name`` and ``author_email`` are the commit identity (the engine's bot identity).
    ``run_id`` is the run's full ``run_…`` id: ``github.post_pull_request_review`` marks its review
    with it (S30-5), and without it that tool is not offered. When given, ``branch`` must be
    ``run_branch(run_id)``, so the two can never name different runs.
    """

    repository: str
    base_ref: str
    branch: str
    api_base_url: str
    git_base_url: str
    author_name: str = DEFAULT_AUTHOR_NAME
    author_email: str = DEFAULT_AUTHOR_EMAIL
    run_id: str | None = None

    def __post_init__(self) -> None:
        try:
            check_repository(self.repository)
        except ApiError:
            raise ValueError("repository is not one owner/name") from None
        # The kernel's rule for a run branch: a plain branch name under oaf/.
        Checkout(path="/", branch=self.branch)
        if not self.base_ref or self.base_ref.startswith(("-", "refs/")) or ".." in self.base_ref:
            raise ValueError("base_ref is a plain branch name")
        if not self.api_base_url:
            raise ValueError("api_base_url is required")
        if not _GIT_ROUTE_BASE.fullmatch(self.git_base_url):
            raise ValueError("git_base_url is a broker route's base URL, ending /c/<route>")
        if self.run_id is not None and run_branch(self.run_id) != self.branch:
            raise ValueError("branch is not the run's own branch")

    @property
    def owner(self) -> str:
        return self.repository.split("/", 1)[0]

    @classmethod
    def from_run_spec(
        cls,
        checkout: Checkout,
        routes: Sequence[BoxRoute],
        *,
        author_name: str = DEFAULT_AUTHOR_NAME,
        author_email: str = DEFAULT_AUTHOR_EMAIL,
        run_id: str | None = None,
    ) -> "GitBinding":
        """The binding for an ``EngineRunSpec``'s ``checkout`` and ``routes`` (M07 *The minimal
        engine in slice 2*): the checkout's remote is ``<github_git route base_url>/<owner>/<name>
        .git``, and the ``github_api`` route is the one of the same connection. ``run_id`` is the
        spec's ``run_id``; pass it so the run can post a review.

        ``ValueError`` when the spec does not hold that shape: no remote, ref or branch, no
        ``github_git`` route the remote sits under, or no ``github_api`` route of its connection.
        """
        if checkout.remote is None or checkout.ref is None or checkout.branch is None:
            raise ValueError("the checkout names no remote, ref or branch")
        for git_route in routes:
            if git_route.connection_id is None or not git_route.route.endswith(".github_git"):
                continue
            prefix = git_route.base_url.rstrip("/") + "/"
            if not checkout.remote.startswith(prefix) or not checkout.remote.endswith(".git"):
                continue
            repository = checkout.remote[len(prefix) : -len(".git")]
            api = [
                r
                for r in routes
                if r.connection_id == git_route.connection_id and r.route.endswith(".github_api")
            ]
            if len(api) != 1:
                raise ValueError("the checkout's connection has no single github_api route")
            return cls(
                repository=repository,
                base_ref=checkout.ref,
                branch=checkout.branch,
                api_base_url=api[0].base_url,
                git_base_url=git_route.base_url.rstrip("/"),
                author_name=author_name,
                author_email=author_email,
                run_id=run_id,
            )
        raise ValueError("the checkout's remote is not under a github_git route")


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _MESSAGE_CHARS else text[: _MESSAGE_CHARS - 1] + "…"


@dataclass
class PullRequestOpener:
    """Runs the five steps for one checkout. ``git_argv`` records every git command it ran
    (arguments only, never the environment), for the never-force-push test and for diagnosis."""

    checkout: Path
    binding: GitBinding
    broker_token: SecretStr = field(repr=False)
    broker_access: BrokerAccess = field(repr=False)
    git_argv: list[tuple[str, ...]] = field(default_factory=list, repr=False)

    # --- the tool --------------------------------------------------------------------------

    def open(self, args: dict[str, Any]) -> dict[str, Any]:
        title = str(args["title"])
        body = str(args.get("body", ""))
        self._on_run_branch()
        existing = self._find_open_pull()  # step 1
        if existing is not None:
            return {**existing, "created": False}
        if self._dirty():  # step 2
            self._commit(title, body)
        if self._commits_beyond_base() == 0:  # step 3
            raise ToolFailure(
                "git.nothing_to_commit", "the run's branch has no commit beyond the base branch"
            )
        head = self._git("rev-parse", "--verify", f"refs/heads/{self.binding.branch}").strip()
        if not self._remote_has(head):  # step 4
            self._push(head)
        return {**self._create_pull(title, body), "created": True}  # step 5

    # --- git -------------------------------------------------------------------------------

    def _env(
        self, *, lease: Lease | None = None, routes: dict[str, str] | None = None
    ) -> dict[str, str]:
        """A clean environment for one git child: no system or global config (so no credential
        helper and no stored header applies), no prompt, and, for a command that reaches the
        broker, the ``lease``: its token as an extra header and its URL in place of the remote's,
        given through ``GIT_CONFIG_COUNT``. Never the broker token itself."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/w/home"),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
        }
        if lease is not None:
            token = lease.token.get_secret_value()
            config = [("http.extraHeader", f"Authorization: Bearer {token}")]
            for route, target in (routes or {}).items():
                if lease.urls[route] != target:
                    config.append((f"url.{lease.urls[route]}.insteadOf", target))
            env["GIT_CONFIG_COUNT"] = str(len(config))
            for i, (key, value) in enumerate(config):
                env[f"GIT_CONFIG_KEY_{i}"] = key
                env[f"GIT_CONFIG_VALUE_{i}"] = value
            env |= {
                # git prints no body of a refusal that is not text/plain, and the broker answers
                # in the kernel's JSON error shape; its curl trace (to stderr, read by
                # ``_run_network``, never logged) carries the body, so the refusal code can reach
                # the result. ``GIT_TRACE_CURL_NO_DATA`` would drop that body too, so the pack
                # lines are dropped as they stream instead. git redacts the Authorization header
                # in the trace, and ``_push_reason`` scrubs the token too.
                "GIT_TRACE_CURL": "2",
                "GIT_TRACE_REDACT": "1",
            }
        return env

    def _run(
        self, *args: str, network: bool = False, stdin: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        argv = (
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "credential.helper=",
            "-c",
            "http.followRedirects=false",
            "-c",
            "commit.gpgSign=false",
            *args,
        )
        self.git_argv.append(tuple(args))
        if network:
            return self._run_network(argv)
        return subprocess.run(
            argv,
            cwd=self.checkout,
            env=self._env(),
            input=stdin,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )

    def _run_network(self, argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        """A git command that reaches the broker, with its curl trace on stderr read as it
        streams: ``=> Send data`` lines (the pack, as large as the push) are dropped unread, a
        broker refusal code is kept the moment it passes, and of the rest only the last
        ``MAX_TRACE_BYTES`` are kept. So memory stays bounded whatever the push's size.

        The command runs inside one lease on the ``github_git`` route, which ends when it does;
        the lease's token is scrubbed from what is kept, as the broker token is."""
        routes = self._git_route()
        with (
            self._isolated() as (git_dir, cwd),
            self.broker_access.lease(self.broker_token, routes) as lease,
        ):
            isolated = (argv[0], f"--git-dir={git_dir}", *argv[1:])
            done = self._run_leased(isolated, lease, routes, cwd)
            token = lease.token.get_secret_value()
        return subprocess.CompletedProcess(
            argv,
            done.returncode,
            done.stdout.replace(token, "[secret]"),
            done.stderr.replace(token, "[secret]"),
        )

    @contextmanager
    def _isolated(self) -> Iterator[tuple[Path, Path]]:
        """A bare repository of this call's own, for a command that reaches the broker: a fresh
        ``0700`` directory, created by ``git init`` from an empty template, whose objects are
        the checkout's (``objects/info/alternates``) and whose shallow list is a copy of the
        checkout's. **No configuration of the checkout is read by that command**: the agent's shell
        can write the checkout's ``.git/config`` (``http.proxy``, ``http.<url>.proxy``,
        ``url.<x>.insteadOf``, ``include.path``, ``core.sshCommand``, a credential helper, ...),
        and any of those could send git elsewhere. Yields the repository and the directory to run
        in (its parent, outside the checkout)."""
        git_dir = Path(self._git("rev-parse", "--absolute-git-dir").strip())
        with tempfile.TemporaryDirectory(prefix="oaf-git-") as tmp:
            root = Path(tmp)
            template = root / "template"
            template.mkdir()
            repo = root / "repo.git"
            made = subprocess.run(
                ["git", "init", "--bare", "--quiet", f"--template={template}", str(repo)],
                cwd=root,
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_S,
                check=False,
            )
            if made.returncode != 0:
                raise RuntimeError("git init failed")
            (repo / "objects" / "info").mkdir(parents=True, exist_ok=True)
            (repo / "objects" / "info" / "alternates").write_text(f"{git_dir / 'objects'}\n")
            shallow = git_dir / "shallow"
            if shallow.is_file():
                (repo / "shallow").write_bytes(shallow.read_bytes())
            yield repo, root

    def _remote_url(self) -> str:
        """The run's repository on its ``github_git`` route, from the binding (the spec), never
        from the checkout."""
        return f"{self.binding.git_base_url}/{self.binding.repository}.git"

    def _git_route(self) -> dict[str, str]:
        """What a git command's lease covers: ``{route name: the run's repository URL on it}``,
        from the binding alone, so the lease reaches that one repository and not every one the
        route's connection can. The checkout's ``origin`` must name exactly that URL: the agent's
        shell can rewrite that config, and a push it redirected is refused, never sent
        (oaf-engines#133)."""
        configured = self._run("config", "--get", "remote.origin.url").stdout.strip()
        if configured != self._remote_url():
            raise ToolFailure(
                "git.push_failed", "the checkout's remote is not the run's repository"
            )
        return {self.binding.git_base_url.rsplit("/c/", 1)[1]: self._remote_url()}

    def _run_leased(
        self, argv: tuple[str, ...], lease: Lease, routes: dict[str, str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=self._env(lease=lease, routes=routes),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        )
        assert proc.stdout is not None and proc.stderr is not None
        tail: deque[str] = deque()
        kept = [0]
        codes: list[str] = []
        out: list[str] = []

        def read_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                if _SEND_DATA in line:
                    continue
                if not codes and (match := _BROKER_CODE.search(line)):
                    codes.append(match[0])
                tail.append(line)
                kept[0] += len(line)
                while kept[0] > MAX_TRACE_BYTES and len(tail) > 1:
                    kept[0] -= len(tail.popleft())

        def read_stdout() -> None:
            # Porcelain output, small; anything past the cap is drained, not kept.
            assert proc.stdout is not None
            size = 0
            for chunk in iter(lambda: proc.stdout.read(65536) if proc.stdout else "", ""):
                if size < MAX_TRACE_BYTES:
                    out.append(chunk[: MAX_TRACE_BYTES - size])
                    size += len(out[-1])

        readers = [threading.Thread(target=f, daemon=True) for f in (read_stderr, read_stdout)]
        for reader in readers:
            reader.start()
        try:
            returncode = proc.wait(timeout=_GIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            returncode = proc.wait()
        for reader in readers:
            reader.join(timeout=5)
        stderr = "".join(tail)[-MAX_TRACE_BYTES:]
        if codes:
            stderr = f"{codes[0]}\n{stderr}"
        return subprocess.CompletedProcess(argv, returncode, "".join(out), stderr)

    def _git(self, *args: str) -> str:
        done = self._run(*args)
        if done.returncode != 0:
            # A local git command that fails is the runner's fault, not the agent's: raise, and
            # the runner returns platform.internal without this text.
            raise RuntimeError(f"git {args[0]} failed")
        return done.stdout

    def _on_run_branch(self) -> None:
        current = self._git("symbolic-ref", "--quiet", "HEAD").strip()
        if current != f"refs/heads/{self.binding.branch}":
            raise RuntimeError("the checkout is not on the run's branch")

    def _dirty(self) -> bool:
        return bool(self._git("status", "--porcelain", "--untracked-files=all").strip())

    def _commit(self, title: str, body: str) -> None:
        self._git("add", "--all")
        b = self.binding
        done = self._run(
            "-c",
            f"user.name={b.author_name}",
            "-c",
            f"user.email={b.author_email}",
            "commit",
            "--quiet",
            "--no-verify",
            "--cleanup=verbatim",
            "--file=-",
            stdin=title if not body.strip() else f"{title}\n\n{body}",
        )
        if done.returncode != 0:
            raise RuntimeError("git commit failed")

    def _commits_beyond_base(self) -> int:
        base = f"refs/remotes/origin/{self.binding.base_ref}"
        out = self._git("rev-list", "--count", f"{base}..refs/heads/{self.binding.branch}")
        return int(out.strip())

    def _remote_head(self) -> str | None:
        ref = f"refs/heads/{self.binding.branch}"
        done = self._run("ls-remote", self._remote_url(), ref, network=True)
        if done.returncode != 0:
            raise ToolFailure("git.push_failed", self._push_reason(done))
        for line in done.stdout.splitlines():
            sha, _, name = line.partition("\t")
            if name == ref and _SHA.match(sha):
                return sha
        return None

    def _remote_has(self, head: str) -> bool:
        """Whether the remote branch already holds ``head``: at it, or ahead of it with ``head``
        among its ancestors (someone built on the run's pushed commit). A remote commit this
        checkout does not have cannot be checked, so it counts as not holding it, and the push
        that follows is refused as a non-fast-forward rather than forced."""
        remote = self._remote_head()
        if remote is None:
            return False
        if remote == head:
            return True
        done = self._run("merge-base", "--is-ancestor", head, remote)
        return done.returncode == 0

    def _push(self, head: str) -> None:
        """Push ``head`` (the local branch's commit, read from the checkout) to the run's branch.
        The push runs in the call's own repository (``_isolated``), which has the checkout's
        objects but no refs, so its source is the commit itself."""
        ref = f"refs/heads/{self.binding.branch}"
        done = self._run(
            # A request larger than http.postBuffer makes git send a 4-byte probe ("0000") first,
            # which the broker's receive-pack check refuses as a command list it cannot parse,
            # so every push over git's 1 MiB default would fail. One request, buffered in memory
            # up to this size (the workspace is 512 MiB by default), never probes.
            "-c",
            f"http.postBuffer={_POST_BUFFER_BYTES}",
            "push",
            "--porcelain",
            "--no-verify",
            "--no-follow-tags",
            self._remote_url(),
            f"{head}:{ref}",
            network=True,
        )
        if done.returncode != 0:
            raise ToolFailure("git.push_failed", self._push_reason(done))

    def _push_reason(self, done: subprocess.CompletedProcess[str]) -> str:
        """Why the broker or the remote refused: the broker's code if it gave one, else git's own
        reason (``[rejected] (non-fast-forward)``) or the HTTP status. Never a token."""
        text = f"{done.stdout}\n{done.stderr}"
        token = self.broker_token.get_secret_value()
        if token:
            text = text.replace(token, "[secret]")
        if match := _BROKER_CODE.search(text):
            return f"the broker refused the push: {match[0]}"
        for line in text.splitlines():
            if "[rejected]" in line or "[remote rejected]" in line:
                return _short("the remote refused the push: " + line.split("\t")[-1])
        if match := _HTTP_STATUS.search(text):
            return f"the push was refused with HTTP {match[1]}"
        return "the branch could not be pushed"

    # --- the GitHub API, through the github_api route --------------------------------------

    def _client(self) -> httpx.Client:
        return api_client(self.broker_token)

    def _pulls_url(self) -> str:
        return f"{self.binding.api_base_url.rstrip('/')}/repos/{self.binding.repository}/pulls"

    def _find_open_pull(self) -> dict[str, Any] | None:
        b = self.binding
        with self._client() as client:
            response = client.get(
                self._pulls_url(), params={"head": f"{b.owner}:{b.branch}", "state": "open"}
            )
        if response.status_code != 200:
            raise api_failure(response)
        pulls = response.json()
        if not isinstance(pulls, list):
            raise ToolFailure("github.validation_failed", "the pull request list was not a list")
        for pull in pulls:
            if isinstance(pull, dict) and pull.get("state", "open") == "open":
                return self._pull(pull)
        return None

    def _create_pull(self, title: str, body: str) -> dict[str, Any]:
        b = self.binding
        payload = {"title": title, "body": body, "head": b.branch, "base": b.base_ref}
        with self._client() as client:
            response = client.post(self._pulls_url(), json=payload)
        if response.status_code == 201:
            return self._pull(response.json())
        if response.status_code == 422:
            # "A pull request already exists": another attempt got there first; answer with it.
            existing = self._find_open_pull()
            if existing is not None:
                return existing
        raise api_failure(response)

    @staticmethod
    def _pull(pull: Any) -> dict[str, Any]:
        if not isinstance(pull, dict):
            raise ToolFailure("github.validation_failed", "the pull request was not an object")
        number, url = pull.get("number"), pull.get("html_url")
        if not isinstance(number, int) or not isinstance(url, str) or not url:
            raise ToolFailure("github.validation_failed", "the pull request had no number or url")
        return {"number": number, "url": url}


def api_client(broker_token: SecretStr) -> httpx.Client:
    """A client for the ``github_api`` route: the broker token is the only credential, and the
    broker swaps it for the connection's secret on the way out. No redirect is followed and no
    proxy or certificate setting is read from the environment."""
    return httpx.Client(
        headers={
            "Authorization": f"Bearer {broker_token.get_secret_value()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=_API_TIMEOUT_S,
        follow_redirects=False,
        trust_env=False,
    )


def api_failure(response: httpx.Response) -> ToolFailure:
    """The ``ToolFailure`` for a GitHub answer that is not the one expected (S10-7, S30-8): 403 and
    401 ``github.forbidden``, 404 ``github.not_found``, 422 ``github.validation_failed``, anything
    else ``platform.unavailable``.

    The message is **fixed per code**, with the HTTP status. Nothing GitHub wrote reaches it: a
    response body is outside content, and an error message is not marked untrusted by anything but
    the result it rides in. The one addition is a broker refusal code, and only when it is a code
    the kernel catalogues, so it comes from a fixed vocabulary too."""
    status = response.status_code
    if status in (401, 403):
        code = "github.forbidden"
    elif status == 404:
        code = "github.not_found"
    elif status == 422:
        code = "github.validation_failed"
    else:
        code = "platform.unavailable"
    message = f"{_API_MESSAGES[code]} (HTTP {status})"
    broker = _broker_code(response)
    if broker is not None:
        message += f"; the broker refused it: {broker}"
    return ToolFailure(code, message)


_API_MESSAGES = {
    "github.forbidden": "the connection is not allowed to do this on the repository",
    "github.not_found": "the repository or pull request was not found",
    "github.validation_failed": "GitHub refused the request as invalid",
    "platform.unavailable": "GitHub could not be reached or answered with an error",
}


def _broker_code(response: httpx.Response) -> str | None:
    try:
        data = response.json()
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str) or not _BROKER_CODE.fullmatch(code):
        return None
    try:
        assert_known_code(code)
    except UnknownErrorCode:
        return None
    return code
