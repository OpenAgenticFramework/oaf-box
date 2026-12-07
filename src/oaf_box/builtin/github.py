# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""GitHub issues through its REST API (kind ``github_token``; template ``github_api``).

``github.get_issue`` and ``github.list_issues`` read. ``github.create_issue`` and
``github.comment`` act and accept an idempotency key: the posted body ends with a **marker**,
``<!-- oaf-key:<digest> -->``, the key's digest, and an input body that already holds the
marker's opening is refused, so no agent's text can forge one. ``github.find_by_marker``
reconciles both on the original input: ``done`` with the one item whose body ends with the
marker, ``unknown`` otherwise. **Never ``not_done``**: a marker anyone can edit out of a body is
no proof the write did not happen, so finding none leaves the decision to a person.
"""

import json
import urllib.parse
from typing import Any

from ._route import Failure, Response, connection_route, key_digest, refused, send

TEMPLATE = "github_api"
MARKER_OPENING = "<!-- oaf-key:"
#: Where ``find_by_marker`` looks: the newest issues, and every comment of one issue.
ISSUE_PAGES = 3
COMMENT_PAGES = 10
PER_PAGE = 100
_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


def marker(key: str) -> str:
    return f"{MARKER_OPENING}{key_digest(key)} -->"


def _failure(answer: Response) -> Failure:
    status = answer.status
    if status in (401, 403):
        code = "github.forbidden"
    elif status == 404:
        code = "github.not_found"
    elif status == 422:
        code = "github.validation_failed"
    elif status == 429:
        code = "github.rate_limited"
    else:
        code = "platform.unavailable"
    return refused(answer, code, "GitHub did not answer as expected")


def _repo(given: dict[str, Any]) -> str:
    owner, _, name = str(given["repository"]).partition("/")
    return f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(name, safe='')}"


def _call(method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    headers = dict(_HEADERS)
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    answer = send(connection_route(TEMPLATE), method, path, headers=headers, body=body)
    if answer.status not in (200, 201):
        raise _failure(answer)
    return answer.json()


def _issue(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise Failure("tool.output_invalid", "GitHub did not answer an object")
    return data


def _login(item: dict[str, Any]) -> str:
    user = item.get("user")
    return str(user.get("login", "")) if isinstance(user, dict) else ""


def get_issue(given: dict[str, Any]) -> dict[str, Any]:
    issue = _issue(_call("GET", f"{_repo(given)}/issues/{int(given['number'])}"))
    labels = [
        str(label.get("name", "")) for label in issue.get("labels") or [] if isinstance(label, dict)
    ]
    return {
        "number": int(issue.get("number", 0)),
        "title": str(issue.get("title", "")),
        "state": str(issue.get("state", "")),
        "body": str(issue.get("body") or ""),
        "author": _login(issue),
        "labels": labels,
        "comments": int(issue.get("comments", 0)),
        "html_url": str(issue.get("html_url", "")),
        "is_pull_request": "pull_request" in issue,
    }


def list_issues(given: dict[str, Any]) -> dict[str, Any]:
    params = urllib.parse.urlencode(
        {
            "state": str(given.get("state", "open")),
            "per_page": int(given.get("per_page", 30)),
            "page": int(given.get("page", 1)),
        }
    )
    listed = _call("GET", f"{_repo(given)}/issues?{params}")
    if not isinstance(listed, list):
        raise Failure("tool.output_invalid", "GitHub did not answer a list")
    return {
        "issues": [
            {
                "number": int(i.get("number", 0)),
                "title": str(i.get("title", "")),
                "state": str(i.get("state", "")),
                "author": _login(i),
                "html_url": str(i.get("html_url", "")),
                "is_pull_request": "pull_request" in i,
            }
            for i in listed
            if isinstance(i, dict)
        ]
    }


def _marked(body: str, key: str | None) -> str:
    if MARKER_OPENING in body:
        raise Failure("tool.input_invalid", "the body may not contain the platform's marker")
    return body if key is None else f"{body}\n\n{marker(key)}"


def create_issue(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    payload = {
        "title": str(given["title"]),
        "body": _marked(str(given.get("body", "")), oaf_idempotency_key),
    }
    issue = _issue(_call("POST", f"{_repo(given)}/issues", payload))
    return {"number": int(issue.get("number", 0)), "html_url": str(issue.get("html_url", ""))}


def comment(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    payload = {"body": _marked(str(given["body"]), oaf_idempotency_key)}
    path = f"{_repo(given)}/issues/{int(given['number'])}/comments"
    made = _issue(_call("POST", path, payload))
    return {"id": int(made.get("id", 0)), "html_url": str(made.get("html_url", ""))}


def _scan(path: str, pages: int, mark: str) -> list[dict[str, Any]]:
    """Items under ``path`` whose body ends with ``mark``, on at most ``pages`` pages."""
    found: list[dict[str, Any]] = []
    for page in range(1, pages + 1):
        sep = "&" if "?" in path else "?"
        listed = _call("GET", f"{path}{sep}per_page={PER_PAGE}&page={page}")
        if not isinstance(listed, list):
            raise Failure("tool.output_invalid", "GitHub did not answer a list")
        found += [
            i
            for i in listed
            if isinstance(i, dict) and str(i.get("body") or "").rstrip().endswith(mark)
        ]
        if len(listed) < PER_PAGE:
            break
    return found


def find_by_marker(given: dict[str, Any], oaf_idempotency_key: str | None = None) -> dict[str, Any]:
    """Reconcile ``github.create_issue`` (no ``number`` in the input) or ``github.comment``."""
    if oaf_idempotency_key is None:
        return {"outcome": "unknown"}
    mark = marker(oaf_idempotency_key)
    try:
        if "number" in given:
            path = f"{_repo(given)}/issues/{int(given['number'])}/comments"
            found = _scan(path, COMMENT_PAGES, mark)
            result = [
                {"id": int(i.get("id", 0)), "html_url": str(i.get("html_url", ""))} for i in found
            ]
        else:
            path = f"{_repo(given)}/issues?state=all&sort=created&direction=desc"
            found = _scan(path, ISSUE_PAGES, mark)
            found = [i for i in found if "pull_request" not in i]
            result = [
                {"number": int(i.get("number", 0)), "html_url": str(i.get("html_url", ""))}
                for i in found
            ]
    except Failure:
        return {"outcome": "unknown"}
    if len(result) == 1:
        return {"outcome": "done", "result": result[0]}
    return {"outcome": "unknown"}
