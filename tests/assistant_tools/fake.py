# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The public API as the assistant's run sees it, in memory, behind the box's real ``BoxClient``.

``FakeAssistantApi`` serves, over an ``httpx.MockTransport``, the operations the assistant's tools
wrap, with the contract behaviour the tests lean on:

* **M06 drafts**: a revision per agent, ``If-Match`` checked (``agent.stale_draft``), the lock
  (``acquire``/``renew``/``release``); ``publishAgent`` and ``startAgentTestRun`` from the run
  credential refuse (``agent.confirmation_required``) unless ``approved_action_id`` names an
  approved, unused ``assistant_change`` of this run confirming exactly that call at the draft's
  current revision, which they then use up (M06 section 3 via ``M09.consume_approved_action``);
* **M09 pending actions**: created by the run (``created_by_run``), answered only by a person
  (``approve`` / ``reject`` here, never through the run's credential);
* **M15**: ``recordAssistantChange`` and ``saveOnboardingProfile`` (the sixth question refused);
* **M08 drafts** (phase 4): the same revision, ``If-Match`` (``workflow.stale_draft``), lock and
  confirmation rules for workflows (``workflow.confirmation_required``); ``checkExpression``
  reports a syntax problem for an expression containing ``!!`` and ``previewExpression`` answers
  ``{value, type}`` only for an item named by reference (``request.validation`` for any field
  that is not one of its own); ``bump_workflow(id)`` is a person's hand edit in the canvas;
* every answer carries ``X-Request-ID``; ``bump(agent_id)`` is a person's hand edit;
  ``fail_next(operation, code)`` scripts a refusal.

``requests`` records every request as ``(operationId, method, path, body, headers)``. The run token
is planted; it is not a credential.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
from oaf_kernel.contracts.m08_workflows import WorkflowGraph, WorkflowSettings
from oaf_kernel.expressions import CelExpressionLibrary
from oaf_kernel.expressions.models import ExpressionError
from oaf_kernel.workflows.node_kinds import CATALOGUE_V1
from oaf_kernel.workflows.recipes import DEFAULT_LIMIT, MAX_QUERY_LENGTH, search_recipes
from oaf_kernel.workflows.shapes import draft_scope_shapes
from pydantic import SecretStr

from oaf_box.agent.client import BoxClient, new_http_client
from oaf_box.agent.tokens import BoxTokens
from oaf_box.assistant_tools._api import OPERATIONS

API_URL = "http://relay.box.invalid:8081"
RUN_ID = "run_assistant0000000000000000000001"
RUN_TOKEN = "planted-run-token-assistant-0001"
CONVERSATION_ID = "asc_0000000000000000000000000001"

_ROUTES = [
    (op, method, re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path) + "$"))
    for op, (method, path) in OPERATIONS.items()
]


#: M08's operations (phase 4), served by ``_serve_workflows``.
_M08 = frozenset(
    {
        "createWorkflow",
        "getWorkflow",
        "updateWorkflowDraft",
        "acquireWorkflowLock",
        "renewWorkflowLock",
        "releaseWorkflowLock",
        "previewExpression",
        "checkExpression",
        "listNodeKinds",
        "listRecipes",
        "startWorkflowTestRun",
        "publishWorkflow",
        "startWorkflowTriggers",
        "stopWorkflowTriggers",
    }
)

#: Two catalogue entries, as ``listNodeKinds`` answers them.
NODE_KINDS = [
    {
        "slug": "trigger.manual",
        "version": 1,
        "group": "trigger",
        "step": "platform",
        "default_mode": "all_items",
        "modes": ["all_items"],
        "inputs": [],
        "outputs": ["main"],
        "settings_schema": {"type": "object"},
        "label_key": "node_kind.trigger.manual",
        "deprecated": False,
    },
    {
        "slug": "data.set",
        "version": 1,
        "group": "data",
        "step": "box",
        "default_mode": "per_item",
        "modes": ["per_item"],
        "inputs": ["main"],
        "outputs": ["main"],
        "settings_schema": {"type": "object"},
        "label_key": "node_kind.data.set",
        "deprecated": False,
    },
]


def _error(status: int, code: str, details: dict[str, Any] | None = None) -> httpx.Response:
    error: dict[str, Any] = {"code": code, "message": "refused"}
    if details is not None:
        error["details"] = details
    return httpx.Response(status, json={"error": error})


@dataclass
class Recorded:
    operation: str
    method: str
    path: str
    body: Any
    headers: dict[str, str]
    query: dict[str, str] = field(default_factory=dict)


@dataclass
class FakeAssistantApi:
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    workflows: dict[str, dict[str, Any]] = field(default_factory=dict)
    workflows_published: list[tuple[str, int]] = field(default_factory=list)
    trigger_changes: list[tuple[str, int, bool]] = field(default_factory=list)
    workflow_test_runs: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    actions: dict[str, dict[str, Any]] = field(default_factory=dict)
    changes: list[dict[str, Any]] = field(default_factory=list)
    published: list[tuple[str, int]] = field(default_factory=list)
    test_runs: list[str] = field(default_factory=list)
    profile: dict[str, Any] = field(
        default_factory=lambda: {"user_id": "usr_1", "questions_asked": 0, "completed": False}
    )
    requests: list[Recorded] = field(default_factory=list)
    failures: dict[str, list[tuple[str, dict[str, Any] | None, int]]] = field(default_factory=dict)
    #: When set, a publish commits and is then answered with this code, as M08 answers when M11
    #: refuses to turn the new version's triggers on (``details.triggers_inactive``).
    triggers_refuse: str | None = None
    #: False answers that refusal with no ``details``, as a refusal from an older API would.
    triggers_refuse_details: bool = True
    #: The run's own events, as ``appendRunEvents`` stored them (the box's event sender).
    run_events: list[dict[str, Any]] = field(default_factory=list)
    #: Other runs' events, as ``listRunEvents`` answers them: run id -> events, each with its
    #: ``epoch`` and ``seq``. ``after`` is M09's ``<epoch>.<seq>`` cursor, refused as
    #: ``run.event_cursor_invalid`` when it is anything else (OpenAgenticFramework#733).
    events: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: ``getRun``'s answers for a run, one status per read, the last one kept once the others are
    #: used (OpenAgenticFramework#741); a run not named here is ``failed``.
    run_statuses: dict[str, list[str]] = field(default_factory=dict)
    #: Extra fields of ``getRun``'s answer for a run (its ``output``, ``data_kept``...).
    run_fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Operations whose next request reaches the API and gets no answer (a read timeout).
    drops: list[str] = field(default_factory=list)
    #: True stores each ``assistant_change`` already approved by the setting, as M9 does for the
    #: workspace's *Act without asking* or a build's own rule (OpenAgenticFramework#572, #591).
    approve_at_creation: bool = False
    #: M05's API catalogue (OpenAgenticFramework#598): entries by slug, as
    #: ``getApiCatalogueEntry`` answers them; ``imports`` records each import as
    #: ``(slug, body)``; ``catalogue_imports`` are the claims, action id -> (request, answer).
    catalogue: dict[str, dict[str, Any]] = field(default_factory=dict)
    imports: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    catalogue_claims: dict[str, tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=dict)
    #: M04's ``listModels`` and ``listProviders`` answers (OpenAgenticFramework#653), verbatim.
    models: dict[str, Any] = field(default_factory=lambda: {"items": [], "next_cursor": None})
    providers: dict[str, Any] = field(default_factory=lambda: {"items": [], "next_cursor": None})
    #: ``listConnections``' items, verbatim, when set (OpenAgenticFramework#754); ``None`` keeps
    #: the one outside-text item every list answers.
    connection_items: list[dict[str, Any]] | None = None
    #: ``listConnections``' and ``listConnectionKinds``' whole body, verbatim, when set: the
    #: envelope too, for oaf-box#122. Takes precedence over ``connection_items``.
    connection_body: Any = None
    connection_kinds_body: Any = None
    #: ``listRuns``' rows (M09 ``RunSummary``), oldest first, served newest first for an
    #: ``agent_id`` or ``workflow_id`` query, paged by ``limit`` and ``cursor``
    #: (OpenAgenticFramework#750). A test run the fake starts joins them with ``test_run_status``.
    runs: list[dict[str, Any]] = field(default_factory=list)
    test_run_status: str = "succeeded"
    #: ``getTool``'s ``effect`` per tool id (OpenAgenticFramework#788); a tool not named here is
    #: described with no effect, as a descriptor the box cannot read would be.
    tool_effects: dict[str, str] = field(default_factory=dict)
    _seq: int = 0

    # ------------------------------------------------------------------ test controls

    def client(self) -> BoxClient:
        tokens = BoxTokens(
            run_id=RUN_ID,
            fencing=1,
            run_token=SecretStr(RUN_TOKEN),
            api_url=API_URL,
            broker_url=None,
            broker_token=None,
            provider_base_url=None,
        )
        return BoxClient(tokens, new_http_client(httpx.MockTransport(self._handle)))

    def add_agent(self, name: str = "Helper", *, tested: bool = False, **fields: Any) -> str:
        """An agent draft; ``tested`` also lists one draft test of it that succeeded, which the
        publish tool requires outside a workflow build (OpenAgenticFramework#68)."""
        agent_id = self._id("agt")
        self.agents[agent_id] = {
            "id": agent_id,
            "name": name,
            "prompt": "",
            "state": "draft",
            "revision": 1,
            "tools": [],
            "child_agents": [],
            "created_by": "usr_1",
            "created_at": "2026-11-18T00:00:00Z",
            "updated_at": "2026-11-18T00:00:00Z",
            **fields,
        }
        if tested:
            self.add_run("agent", agent_id, status="succeeded")
        return agent_id

    def add_workflow(self, name: str = "Triage", *, tested: bool = True, **fields: Any) -> str:
        """A workflow draft; ``tested`` also lists one draft test of it that succeeded, which M08
        requires before any publish (OpenAgenticFramework#750: the publish tools read it)."""
        workflow_id = self._id("wf")
        self.workflows[workflow_id] = {
            "id": workflow_id,
            "name": name,
            "description": "",
            "state": "draft",
            "revision": 1,
            "graph": {"nodes": [], "edges": []},
            "settings": {},
            "problems": [],
            "created_by": "usr_1",
            "created_at": "2026-11-19T00:00:00Z",
            "updated_at": "2026-11-19T00:00:00Z",
            **fields,
        }
        if tested:
            self.add_run("workflow", workflow_id, status="succeeded")
        return workflow_id

    def add_catalogue_entry(self, slug: str = "github", **fields: Any) -> dict[str, Any]:
        entry = {
            "slug": slug,
            "title": "GitHub",
            "description": "outside text",
            "server_host": "api.github.com",
            "keywords": ["github"],
            "enabled": True,
            "settings_revision": 1,
            "document_digest": "sha256:" + "a" * 64,
            "imports": [],
            "addable_public": ["repos/list-for-org"],
            "addable_with_connection": ["repos/list-for-org", "issues/create"],
            "operations": [
                {
                    "key": "repos/list-for-org",
                    "method": "GET",
                    "path": "/orgs/{org}/repos",
                    "summary": "List organization repositories",
                    "effect": "read",
                    "needs_connection": False,
                },
                {
                    "key": "issues/create",
                    "method": "POST",
                    "path": "/repos/{owner}/{repo}/issues",
                    "summary": "Create an issue",
                    "effect": "write_act",
                    "needs_connection": True,
                },
            ],
            "connection_kinds": ["github_token"],
            **fields,
        }
        self.catalogue[slug] = entry
        return entry

    def bump_workflow(self, workflow_id: str, **fields: Any) -> None:
        """A person's hand edit in the canvas."""
        self.workflows[workflow_id].update(fields)
        self.workflows[workflow_id]["revision"] += 1

    def bump(self, agent_id: str, **fields: Any) -> None:
        """A person's hand edit in the split view."""
        self.agents[agent_id].update(fields)
        self.agents[agent_id]["revision"] += 1

    def fail_next(
        self,
        operation: str,
        code: str,
        *,
        details: dict[str, Any] | None = None,
        status: int = 409,
    ) -> None:
        self.failures.setdefault(operation, []).append((code, details, status))

    def answer(self, action_id: str, decision: str) -> None:
        """A person approves or rejects (the run's credential never can)."""
        self.actions[action_id]["status"] = "approved" if decision == "approve" else "rejected"
        self.actions[action_id]["answered_by_kind"] = "session"

    def operations(self) -> list[str]:
        return [r.operation for r in self.requests]

    # ------------------------------------------------------------------ transport

    def add_run(
        self,
        kind: str,
        target_id: str,
        *,
        status: str,
        test: bool = True,
        parent_run_id: str | None = None,
    ) -> str:
        """One ``listRuns`` row for ``kind`` (``agent`` or ``workflow``) ``target_id``: a draft
        test (``test``, no parent, a snapshot and no version) unless told otherwise."""
        run_id = self._id("run")
        ended = status in ("succeeded", "failed", "cancelled", "timed_out")
        self.runs.append(
            {
                "id": run_id,
                "kind": kind,
                "definition": {
                    "kind": kind,
                    "id": target_id,
                    "version": None if test else 1,
                    "test_snapshot_id": self._id("snp") if test else None,
                },
                "status": status,
                "trigger_id": None,
                "parent_run_id": parent_run_id,
                "test": test,
                "started_at": "2026-12-03T17:00:00Z",
                "ended_at": "2026-12-03T17:01:00Z" if ended else None,
            }
        )
        return run_id

    def set_run_status(self, run_id: str, status: str) -> None:
        row = next(r for r in self.runs if r["id"] == run_id)
        ended = status in ("succeeded", "failed", "cancelled", "timed_out")
        row.update(status=status, ended_at="2026-12-03T17:01:00Z" if ended else None)

    def _list_runs(self, query: dict[str, str]) -> httpx.Response:
        kind, target = (
            ("agent", query["agent_id"])
            if "agent_id" in query
            else ("workflow", query["workflow_id"])
        )
        rows = [
            r
            for r in reversed(self.runs)
            if r["definition"]["kind"] == kind and r["definition"]["id"] == target
        ]
        start = int(query.get("cursor", 0))
        limit = int(query.get("limit", 50))
        page = rows[start : start + limit]
        more = start + limit < len(rows)
        return httpx.Response(
            200, json={"items": page, "next_cursor": str(start + limit) if more else None}
        )

    def _id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:030d}"

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {RUN_TOKEN}"
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        if request.method == "POST" and path == f"/v1/runs/{RUN_ID}/events":
            # The run's own ``appendRunEvents`` (own_run scope), not an assistant operation.
            ids = []
            for event in body["events"]:
                self.run_events.append(event)
                ids.append(self._id("evt"))
            return httpx.Response(200, json={"items": [{"id": i} for i in ids]})
        found = [
            (operation, m)
            for operation, method, pattern in _ROUTES
            if method == request.method and (m := pattern.match(path))
        ]
        if not found:
            return _error(404, "request.not_found")
        operation, match = found[0]
        headers = {k.lower(): v for k, v in request.headers.items()}
        self.requests.append(
            Recorded(operation, request.method, path, body, headers, dict(request.url.params))
        )
        if operation in self.drops:
            self.drops.remove(operation)
            raise httpx.ReadTimeout("no answer", request=request)
        queued = self.failures.get(operation)
        if queued:
            code, details, status = queued.pop(0)
            return _error(status, code, details)
        query = dict(request.url.params)
        response = self._serve(operation, match.groupdict(), query, body, headers)
        response.headers["X-Request-ID"] = self._id("req")
        return response

    def _serve(
        self,
        op: str,
        path: dict[str, str],
        query: dict[str, str],
        body: Any,
        headers: dict[str, str],
    ) -> httpx.Response:
        if op in _M08:
            return self._serve_workflows(op, path, query, body, headers)
        agent = self.agents.get(path.get("agent_id", ""))
        if op == "listAgents":
            return httpx.Response(200, json={"items": list(self.agents.values())})
        if op in ("getAgent", "getAgentVersion"):
            return httpx.Response(200, json=agent) if agent else _error(404, "agent.not_found")
        if op == "createAgent":
            agent_id = self.add_agent(body["name"])
            return httpx.Response(201, json=self.agents[agent_id])
        if agent is None and "agent_id" in path:
            return _error(404, "agent.not_found")
        if op == "updateAgentDraft":
            assert agent is not None
            if headers.get("if-match") != str(agent["revision"]):
                return _error(409, "agent.stale_draft")
            agent.update(body)
            agent["revision"] += 1
            return httpx.Response(200, json=agent)
        if op in ("acquireAgentLock", "renewAgentLock"):
            return httpx.Response(
                200,
                json={"holder": "usr_1", "acquired_at": "x", "renewed_at": "x", "expires_at": "x"},
            )
        if op == "releaseAgentLock":
            return httpx.Response(204)
        if op in ("publishAgent", "startAgentTestRun"):
            assert agent is not None
            refusal = self._consume(op, agent, (body or {}).get("approved_action_id"))
            if refusal is not None:
                return refusal
            if op == "publishAgent":
                if headers.get("if-match") != str(agent["revision"]):
                    return _error(409, "agent.stale_draft")
                self.published.append((agent["id"], agent["revision"]))
                return httpx.Response(200, json={"agent_id": agent["id"], "version": 1})
            run_id = self.add_run("agent", agent["id"], status=self.test_run_status)
            self.test_runs.append(run_id)
            return httpx.Response(202, json={"run_id": run_id})
        if op == "createPendingAction":
            action_id = self._id("pa")
            self.actions[action_id] = {
                "id": action_id,
                "kind": body["kind"],
                "status": "open",
                "created_by_run": RUN_ID,
                "confirms": body.get("confirms"),
                "form_schema": body.get("form_schema"),
                "catalogue_import": body.get("catalogue_import"),
                "used_at": None,
                "subject": body["subject"],
                "description": body["description"],
                "answered_by_kind": None,
            }
            if self.approve_at_creation and body["kind"] == "assistant_change":
                self.actions[action_id].update(status="approved", answered_by_kind="setting")
            return httpx.Response(201, json=self.actions[action_id])
        if op == "getPendingAction":
            action = self.actions.get(path["action_id"])
            if action is None:
                return _error(404, "pending_action.not_found")
            return httpx.Response(200, json=action)
        if op == "listConnections" and self.connection_body is not None:
            return httpx.Response(200, json=self.connection_body)
        if op == "listConnectionKinds" and self.connection_kinds_body is not None:
            return httpx.Response(200, json=self.connection_kinds_body)
        if op == "listConnections" and self.connection_items is not None:
            return httpx.Response(200, json={"items": self.connection_items, "next_cursor": None})
        if op == "listRuns" and ("agent_id" in query or "workflow_id" in query):
            return self._list_runs(query)
        if op in ("listTools", "listConnections", "listConnectionKinds", "listRuns"):
            return httpx.Response(200, json={"items": [{"description": "outside text"}]})
        if op in ("getTool", "getToolVersion"):
            described = {"tool_id": path["tool_id"], "description": "x"}
            if path["tool_id"] in self.tool_effects:
                described["effect"] = self.tool_effects[path["tool_id"]]
            return httpx.Response(200, json=described)
        if op == "getRun":
            statuses = self.run_statuses.get(path["run_id"], ["failed"])
            status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
            extra = self.run_fields.get(path["run_id"], {})
            return httpx.Response(200, json={"id": path["run_id"], "status": status, **extra})
        if op == "listRunEvents":
            items = self.events.get(path["run_id"], [])
            after = query.get("after")
            if after is not None:
                if not re.fullmatch(r"[0-9]{1,19}\.[0-9]{1,19}", str(after)):
                    return _error(400, "run.event_cursor_invalid")
                epoch, seq = (int(x) for x in str(after).split("."))
                items = [e for e in items if (e["epoch"], e["seq"]) > (epoch, seq)]
            limit = int(query.get("limit", 100))
            return httpx.Response(200, json={"items": items[:limit], "reset": False})
        if op == "saveOnboardingProfile":
            if body.get("question_asked"):
                if self.profile["questions_asked"] >= 5:
                    return _error(409, "assistant.onboarding_question_limit")
                self.profile["questions_asked"] += 1
            self.profile.update({k: v for k, v in body.items() if k != "question_asked"})
            return httpx.Response(200, json=self.profile)
        if op == "listModels":
            return httpx.Response(200, json=self.models)
        if op == "listProviders":
            return httpx.Response(200, json=self.providers)
        if op == "listApiCatalogue":
            words = query.get("q", "").lower().split()
            items = [
                {k: v for k, v in e.items() if k not in ("operations", "connection_kinds")}
                for e in self.catalogue.values()
                if not words or any(w in json.dumps(e).lower() for w in words)
            ]
            return httpx.Response(200, json={"items": items, "next_cursor": None})
        if op == "getApiCatalogueEntry":
            entry = self.catalogue.get(path["slug"])
            if entry is None:
                return _error(404, "api_catalogue.not_found")
            return httpx.Response(200, json=entry)
        if op == "importApiFromCatalogue":
            return self._import(path["slug"], body)
        if op == "recordAssistantChange":
            assert path["conversation_id"] == CONVERSATION_ID
            change = {"id": self._id("ach"), **body, "undoable": True, "state": "applied"}
            self.changes.append(change)
            return httpx.Response(201, json=change)
        raise AssertionError(op)  # pragma: no cover

    def _serve_workflows(
        self,
        op: str,
        path: dict[str, str],
        query: dict[str, str],
        body: Any,
        headers: dict[str, str],
    ) -> httpx.Response:
        if op == "createWorkflow":
            workflow_id = self.add_workflow(body["name"], description=body.get("description", ""))
            return httpx.Response(201, json=self.workflows[workflow_id])
        if op == "listNodeKinds":
            return httpx.Response(200, json={"items": NODE_KINDS, "next_cursor": None})
        if op == "listRecipes":
            if not 1 <= len(query["q"]) <= MAX_QUERY_LENGTH:  # oaf-api's ``listRecipes``
                return _error(422, "request.validation")
            limit = int(query.get("limit", DEFAULT_LIMIT))
            found = search_recipes(query["q"], limit=limit)
            return httpx.Response(200, json=found.model_dump(mode="json"))
        if op == "checkExpression":
            known = {"expression", "scope_shape", "sample_id", "run_id", "node_id", "workflow_id"}
            if set(body) - known:
                return _error(422, "request.validation")
            if "workflow_id" in body:
                return self._check_against_draft(body)
            if "run_id" in body:
                # M08 reads a run node's items through M9, which admits the assistant's run only
                # while ``previewExpression`` is served: every check by run answers as missing
                # (oaf-api tests/m15/test_workflow_modes.py, OpenAgenticFramework#628).
                return _error(404, "run.not_found")
            problems = (
                [{"code": "expression.syntax", "message_key": "expression.syntax"}]
                if "!!" in body["expression"]
                else []
            )
            return httpx.Response(200, json={"problems": problems, "type": "string"})
        if op == "previewExpression":
            allowed = {"expression", "sample_id", "run_id", "node_id", "item_index", "scope"}
            if set(body) - allowed or not ({"sample_id", "run_id"} & set(body)):
                return _error(422, "request.validation")
            if body.get("scope", "item") == "item" and "item_index" not in body:
                return _error(422, "request.validation", {"field": "item_index"})
            if body.get("scope") == "items" and "item_index" in body:
                return _error(422, "request.validation", {"field": "item_index"})
            if "missing_field" in body["expression"]:
                problem = {
                    "code": "expression.field_missing",
                    "message_key": "expression.field_missing",
                    "position": None,
                    "params": {"field": "missing_field", "item_index": 0},
                }
                return _error(400, "expression.field_missing", {"problem": problem})
            return httpx.Response(200, json={"value": "outside text", "type": "string"})
        workflow = self.workflows.get(path.get("workflow_id", ""))
        if workflow is None:
            return _error(404, "workflow.not_found")
        if op == "getWorkflow":
            return httpx.Response(200, json=workflow)
        if op == "updateWorkflowDraft":
            if headers.get("if-match") != str(workflow["revision"]):
                return _error(412, "workflow.stale_draft")
            workflow.update(body)
            workflow["revision"] += 1
            if workflow.get("state") == "published":
                # M08: the draft of the next version now differs from the live one (#597).
                workflow["unpublished_changes"] = True
            return httpx.Response(200, json=workflow)
        if op in ("acquireWorkflowLock", "renewWorkflowLock"):
            return httpx.Response(
                200,
                json={"holder": "usr_1", "acquired_at": "x", "renewed_at": "x", "expires_at": "x"},
            )
        if op == "releaseWorkflowLock":
            return httpx.Response(204)
        refusal = self._consume(
            op, workflow, (body or {}).get("approved_action_id"), "workflow.confirmation_required"
        )
        if refusal is not None:
            return refusal
        if op == "publishWorkflow":
            if headers.get("if-match") != str(workflow["revision"]):
                return _error(412, "workflow.stale_draft")
            self.workflows_published.append((workflow["id"], workflow["revision"]))
            version = len([w for w, _ in self.workflows_published if w == workflow["id"]])
            # M08 section 3 step 11: published, and the draft revision moves on.
            workflow.update(state="published", published_version=version, unpublished_changes=False)
            workflow["revision"] += 1
            if self.triggers_refuse is not None:
                # Step 12: the version is committed, then M11 refuses to turn its triggers on.
                return httpx.Response(
                    403,
                    json={
                        "error": {
                            "code": self.triggers_refuse,
                            "message": "refused",
                            "details": (
                                {"version": version, "triggers_inactive": True}
                                if self.triggers_refuse_details
                                else {}
                            ),
                        }
                    },
                )
            return httpx.Response(201, json={"workflow_id": workflow["id"], "version": version})
        if op in ("startWorkflowTriggers", "stopWorkflowTriggers"):
            enabled = op == "startWorkflowTriggers"
            if workflow.get("published_version") != body["version"]:
                return _error(409, "workflow.live_version_changed")
            self.trigger_changes.append((workflow["id"], body["version"], enabled))
            return httpx.Response(
                200,
                json={
                    "workflow_id": workflow["id"],
                    "version": body["version"],
                    "enabled": enabled,
                    "on": 1,
                },
            )
        assert op == "startWorkflowTestRun"
        run_id = self.add_run("workflow", workflow["id"], status=self.test_run_status)
        if body.get("input_source") == "trigger":
            # M08 takes the trigger's sample (OpenAgenticFramework#612) and names it.
            self.workflow_test_runs.append((run_id, {"input_source": "trigger"}))
            sample = {"source": "trigger", "node_id": "feed", "title": "Newest post"}
            return httpx.Response(
                202,
                json={"run_id": run_id, "test_snapshot_id": self._id("wsn"), "sample": sample},
            )
        self.workflow_test_runs.append((run_id, body["input"]))
        return httpx.Response(202, json={"run_id": run_id, "test_snapshot_id": self._id("wsn")})

    def _check_against_draft(self, body: dict[str, Any]) -> httpx.Response:
        """``checkExpression`` with ``{workflow_id, node_id}`` (M08 *Amendments (2026-11-28,
        OpenAgenticFramework#628)* point 2.3), answered as oaf-api answers it: the kernel's own
        ``draft_scope_shapes`` over the draft's graph and the real expression library, so the
        ``available`` fields are the catalogue's declared shapes, not this fake's guess."""
        workflow = self.workflows.get(body["workflow_id"])
        if workflow is None:
            return _error(404, "workflow.not_found")
        graph = WorkflowGraph.model_validate(workflow["graph"])
        if body.get("node_id") not in {n.id for n in graph.nodes}:
            return _error(422, "request.validation", {"field": "node_id"})
        library = CelExpressionLibrary()
        try:
            expr = library.parse(body["expression"])
        except ExpressionError as exc:
            return httpx.Response(200, json={"problems": [exc.problem.model_dump(mode="json")]})
        shape = draft_scope_shapes(graph, WorkflowSettings(), CATALOGUE_V1, {}).get(body["node_id"])
        found = [] if shape is None else library.check(expr, shape)
        return httpx.Response(
            200, json={"problems": [p.model_dump(mode="json") for p in found], "type": None}
        )

    def _import(self, slug: str, body: dict[str, Any]) -> httpx.Response:
        """M05 B3 from the run: the approval is used up once, bound to the request (the
        operations, connection and target), and a retry of the same request after a lost answer
        answers the same import."""
        entry = self.catalogue.get(slug)
        if entry is None:
            return _error(404, "api_catalogue.not_found")
        action_id = body.get("approved_action_id") or ""
        request = {k: v for k, v in body.items() if k != "approved_action_id"}
        request["operations"] = sorted(request["operations"])
        claimed = self.catalogue_claims.get(action_id)
        if claimed is not None:
            if claimed[0] != request:
                return _error(409, "pending_action.changed_since_approval")
            return httpx.Response(200, json=claimed[1])
        action = self.actions.get(action_id)
        confirms = (action or {}).get("confirms") or {}
        approved = (action or {}).get("catalogue_import") or {}
        if (
            action is None
            or action["status"] != "approved"
            or confirms.get("operation_id") != "importApiFromCatalogue"
            or confirms.get("target_id") != slug
        ):
            return _error(409, "pending_action.not_approved")
        if action["used_at"] is not None:
            return _error(409, "pending_action.already_used")
        if {**approved, "operations": sorted(approved.get("operations", []))} != request:
            return _error(409, "pending_action.changed_since_approval")
        action["used_at"] = "2026-11-28T00:00:00Z"
        self.imports.append((slug, body))
        answer = {"id": self._id("opi"), "operations": request["operations"]}
        self.catalogue_claims[action_id] = (request, answer)
        return httpx.Response(200, json=answer)

    def _consume(
        self,
        op: str,
        agent: dict[str, Any],
        action_id: str | None,
        missing: str = "agent.confirmation_required",
    ) -> httpx.Response | None:
        action = self.actions.get(action_id or "")
        confirms = (action or {}).get("confirms") or {}
        if (
            action is None
            or action["kind"] != "assistant_change"
            or action["status"] != "approved"
            or action["used_at"] is not None
            or confirms.get("operation_id") != op
            or confirms.get("target_id") != agent["id"]
        ):
            return _error(409, missing)
        if confirms.get("revision") != agent["revision"]:
            return _error(409, "pending_action.changed_since_approval")
        action["used_at"] = "2026-11-18T00:00:00Z"
        return None
