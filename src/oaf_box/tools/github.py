# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The reviewer's two tools (M05 *Slices 3 and 4 additions*, S30-5, S30-8).

* ``github.get_pull_request_files`` reads ``GET /repos/{repository}/pulls/{number}/files``,
  ``per_page=100``, page 1 upwards, at most ``FILES_MAX_PAGES`` pages, stopping at the first
  page with fewer than 100 entries. Each patch is cut at ``PATCH_MAX_BYTES`` of UTF-8 on a
  character boundary, and entries are kept in GitHub's order while the result stays at or under
  ``FILES_RESULT_MAX_BYTES``; ``truncated`` and ``truncated_reasons`` say which cut happened, and
  ``page_limit`` when the tenth page came back full.
* ``github.post_pull_request_review`` posts one review, **always** as event ``COMMENT``, with the
  verdict as the body's first line and the run's marker as its exact final line
  (``posted_review_body``). Before posting it reconciles, and it fails closed: it learns its own
  login (``GET /user``), reads every page of the pull request's reviews (at most
  ``REVIEWS_MAX_PAGES``; a full tenth page is ``github.review_failed``), and counts only its own
  login's reviews whose final line is the run's marker. One such review is returned with the
  verdict **parsed from its posted body**; two or more, or one whose verdict line does not parse,
  is ``github.review_failed``; none, and it posts.

Both call only the ``github_api`` route of the run's connection, through the broker, with the
broker token as their only credential (``api_client``); no GitHub token ever reaches the box.
Their results are always untrusted (the runner reads ``UNTRUSTED_RESULT_TOOLS``).
"""

import json
import threading
from dataclasses import dataclass, field
from typing import Any

import httpx
from oaf_kernel.contracts.m05_tools import (
    FILES_MAX_PAGES,
    FILES_PER_PAGE,
    FILES_RESULT_MAX_BYTES,
    PATCH_MAX_BYTES,
    REVIEWS_MAX_PAGES,
    REVIEWS_PER_PAGE,
    TRUNCATED_REASONS,
    TruncatedReason,
    marker_binds,
    parse_review_verdict,
    posted_review_body,
)
from pydantic import SecretStr

from oaf_box.tools.errors import ToolFailure
from oaf_box.tools.git import GitBinding, api_client, api_failure

__all__ = ["PullRequestReviewer", "cut_patch", "result_bytes"]

# One lock per (run id, pull request number), process-wide, held across the reconcile and the post,
# so two calls in one box can never both find no review and both post. The guard only protects the
# map; the map's entries are never removed (a run reviews a handful of pull requests at most).
_REVIEW_LOCKS: dict[tuple[str, int], threading.Lock] = {}
_REVIEW_LOCKS_GUARD = threading.Lock()


def _review_lock(run_id: str, number: int) -> threading.Lock:
    with _REVIEW_LOCKS_GUARD:
        return _REVIEW_LOCKS.setdefault((run_id, number), threading.Lock())


def result_bytes(value: Any) -> int:
    """The size the 512 KiB cap counts: the UTF-8 bytes of ``json.dumps(value)`` with its defaults
    (ASCII escapes, ``", "`` and ``": "`` separators). That spelling is never shorter than a compact
    or a UTF-8 serialisation of the same value, so a result under the cap here is under it however
    the engine serialises it."""
    return len(json.dumps(value).encode("utf-8"))


def cut_patch(patch: str) -> tuple[str, bool]:
    """``patch`` cut to at most ``PATCH_MAX_BYTES`` of UTF-8 on a character boundary, and whether
    it was cut. A lone surrogate (JSON allows one escaped) counts as the three bytes it encodes to,
    so the cut never raises."""
    raw = patch.encode("utf-8", "surrogatepass")
    if len(raw) <= PATCH_MAX_BYTES:
        return patch, False
    cut = raw[:PATCH_MAX_BYTES]
    # A UTF-8 character is at most four bytes, so at most three trailing bytes are a partial one.
    for back in range(4):
        try:
            return cut[: len(cut) - back].decode("utf-8", "surrogatepass"), True
        except UnicodeDecodeError:
            continue
    raise RuntimeError("a patch could not be cut on a character boundary")


def _envelope(reasons: set[TruncatedReason], files: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = [r for r in TRUNCATED_REASONS if r in reasons]
    return {"files": files, "truncated": bool(ordered), "truncated_reasons": ordered}


def _size(reasons: set[TruncatedReason], sizes: list[int]) -> int:
    """``result_bytes`` of the envelope with entries of these serialised sizes, without
    serialising them again: ``[]`` plus each entry plus ``", "`` between two."""
    return result_bytes(_envelope(reasons, [])) + sum(sizes) + 2 * max(len(sizes) - 1, 0)


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


@dataclass
class PullRequestReviewer:
    """The two tools for one run's repository. ``binding.run_id`` is needed only by the review
    tool; the runner does not offer that tool without it."""

    binding: GitBinding
    broker_token: SecretStr = field(repr=False)

    def _pull_url(self, number: int, part: str) -> str:
        base = self.binding.api_base_url.rstrip("/")
        return f"{base}/repos/{self.binding.repository}/pulls/{number}/{part}"

    def _user_url(self) -> str:
        return f"{self.binding.api_base_url.rstrip('/')}/user"

    # --- github.get_pull_request_files ------------------------------------------------------

    def pull_request_files(self, args: dict[str, Any]) -> dict[str, Any]:
        number = int(args["number"])
        listed: list[Any] = []
        page_limit = False
        with api_client(self.broker_token) as client:
            for page in range(1, FILES_MAX_PAGES + 1):
                response = client.get(
                    self._pull_url(number, "files"),
                    params={"per_page": FILES_PER_PAGE, "page": page},
                )
                if response.status_code != 200:
                    raise api_failure(response)
                entries = response.json()
                if not isinstance(entries, list):
                    raise ToolFailure("github.validation_failed", "the file list was not a list")
                listed.extend(entries)
                if len(entries) < FILES_PER_PAGE:
                    break
            else:
                # The tenth page came back full: there may be more files than were read.
                page_limit = True

        reasons: set[TruncatedReason] = {"page_limit"} if page_limit else set()
        files: list[dict[str, Any]] = []
        sizes: list[int] = []  # each kept entry's serialised size
        for entry in listed:
            item, cut = self._file(entry)
            patch_cut: set[TruncatedReason] = {"patch_cut"} if cut else set()
            would = reasons | patch_cut
            size = result_bytes(item)
            # The exact size of the result with this entry and the reasons it would really carry:
            # the envelope with an empty list, every entry, and ", " between entries.
            if _size(would, [*sizes, size]) > FILES_RESULT_MAX_BYTES:
                reasons.add("result_cut")
                break
            reasons = would
            files.append(item)
            sizes.append(size)
        # Naming result_cut makes the envelope longer; drop from the end until the result fits.
        while files and _size(reasons, sizes) > FILES_RESULT_MAX_BYTES:
            files.pop()
            sizes.pop()
        result = _envelope(reasons, files)
        if result_bytes(result) > FILES_RESULT_MAX_BYTES:  # computed exactly; never trusted blind
            raise RuntimeError("the file list passed its size cap")
        return result

    @staticmethod
    def _file(entry: Any) -> tuple[dict[str, Any], bool]:
        if not isinstance(entry, dict):
            raise ToolFailure("github.validation_failed", "a file entry was not an object")
        filename, status = entry.get("filename"), entry.get("status")
        additions, deletions = _count(entry.get("additions")), _count(entry.get("deletions"))
        patch = entry.get("patch")
        if (
            not isinstance(filename, str)
            or not isinstance(status, str)
            or additions is None
            or deletions is None
            or (patch is not None and not isinstance(patch, str))
        ):
            raise ToolFailure("github.validation_failed", "a file entry had an unexpected shape")
        cut = False
        if patch is not None:
            patch, cut = cut_patch(patch)
        item = {
            "filename": filename,
            "status": status,
            "additions": additions,
            "deletions": deletions,
            "patch": patch,
            "patch_missing": patch is None,
        }
        return item, cut

    # --- github.post_pull_request_review ----------------------------------------------------

    def post_review(self, args: dict[str, Any]) -> dict[str, Any]:
        """Reconcile, then post if nothing matched. The engine calls a run's tools one at a time
        (M05), and the reconcile-then-post section is also serialised per run and pull request
        by a process-wide lock, so concurrent calls in one box still post at most one review."""
        run_id = self.binding.run_id
        if run_id is None:  # the runner never offers the tool then; refuse rather than guess
            raise RuntimeError("the review tool needs the run's id")
        number, verdict, body = int(args["number"]), str(args["verdict"]), str(args["body"])
        try:
            posted = posted_review_body(verdict, body, run_id)
        except ValueError as refused:
            # The kernel's message names the rule, never the body.
            raise ToolFailure("tool.input_invalid", f"body: {refused}") from None
        with _review_lock(run_id, number), api_client(self.broker_token) as client:
            login = self._own_login(client)
            found = self._own_marked_reviews(client, number, login, run_id)
            if len(found) > 1:
                raise ToolFailure(
                    "github.review_failed",
                    "more than one review by this login carries this run's marker",
                )
            if found:
                review = found[0]
                posted_verdict = parse_review_verdict(review["body"])
                if posted_verdict is None:
                    raise ToolFailure(
                        "github.review_failed",
                        "this run's review on the pull request has no verdict line that parses",
                    )
                return self._review(review, posted_verdict)
            response = client.post(
                self._pull_url(number, "reviews"), json={"body": posted, "event": "COMMENT"}
            )
        if response.status_code not in (200, 201):
            raise api_failure(response)
        created = response.json()
        # The verdict comes from the body GitHub says it stored, read by the reconcile's parser.
        text = created.get("body") if isinstance(created, dict) else None
        stored = parse_review_verdict(text) if isinstance(text, str) else None
        if stored is None or stored != verdict:
            raise ToolFailure(
                "github.review_failed", "the created review's verdict line is not the one posted"
            )
        # And its final line is this run's marker, by the reconcile's own check.
        if not isinstance(text, str) or not marker_binds(text, run_id):
            raise ToolFailure(
                "github.review_failed", "the created review does not end with this run's marker"
            )
        return self._review(created, stored)

    def _own_login(self, client: httpx.Client) -> str:
        response = client.get(self._user_url())
        if response.status_code != 200:
            raise api_failure(response)
        data = response.json()
        login = data.get("login") if isinstance(data, dict) else None
        if not isinstance(login, str) or not login:
            raise ToolFailure("github.review_failed", "GitHub named no login for this connection")
        return login

    def _own_marked_reviews(
        self, client: httpx.Client, number: int, login: str, run_id: str
    ) -> list[dict[str, Any]]:
        """Every review of the pull request by ``login`` whose final line is the run's marker.
        ``github.review_failed`` when not every review could be read: a full tenth page, or a
        page that is not a list of objects."""
        found: list[dict[str, Any]] = []
        for page in range(1, REVIEWS_MAX_PAGES + 1):
            response = client.get(
                self._pull_url(number, "reviews"),
                params={"per_page": REVIEWS_PER_PAGE, "page": page},
            )
            if response.status_code != 200:
                raise api_failure(response)
            reviews = response.json()
            if not isinstance(reviews, list) or not all(isinstance(r, dict) for r in reviews):
                raise ToolFailure("github.review_failed", "the review list could not be read")
            for review in reviews:
                user = review.get("user")
                author = user.get("login") if isinstance(user, dict) else None
                text = review.get("body")
                # A marker in anyone else's review is ignored (S30-5).
                if author == login and isinstance(text, str) and marker_binds(text, run_id):
                    found.append(review)
            if len(reviews) < REVIEWS_PER_PAGE:
                return found
        raise ToolFailure(
            "github.review_failed",
            f"the pull request has more reviews than the {REVIEWS_MAX_PAGES} pages read",
        )

    @staticmethod
    def _review(review: Any, verdict: str) -> dict[str, Any]:
        review_id = review.get("id") if isinstance(review, dict) else None
        url = review.get("html_url") if isinstance(review, dict) else None
        if (
            not isinstance(review_id, int)
            or isinstance(review_id, bool)
            or review_id < 1
            or not isinstance(url, str)
            or not url
        ):
            raise ToolFailure("github.review_failed", "the review had no id or url")
        return {"review_id": review_id, "verdict": verdict, "html_url": url}
