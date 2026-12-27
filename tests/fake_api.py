# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""What a box sees around it, in memory: the public API through the relay, and the broker.

``FakeApi`` serves M09 section 3's box-facing paths over an ``httpx.MockTransport`` and answers
them from the kernel's ``FakeOrchestrator``, so fencing, revoked credentials, the ledger's
decisions and run ends are M9's contract behaviour, not this file's. It adds only what the fake
orchestrator does not hold:

* **bearer values**: a claim's run credential gets an opaque token here, which the box reads from
  its token file; an unknown or revoked one is 401 ``auth.unauthenticated``;
* **an outage**: ``down_for(seconds)`` refuses every connection until that much *virtual* time has
  passed (``sleep`` advances it), or ``up()``;
* **M18's two file calls**, a stand-in for the upload link;
* **the relay's body cap**: oaf-api forwards a request body of at most 1 MiB
  (``FORWARD_BODY_LIMIT``) and refuses a longer one with 413 ``request.too_large``; an upload to a
  file link is streamed past it;
* **the broker and the diag-sink**: a provider route ``/c/diag`` that requires the broker token and
  counts effects per idempotency key, as the glue's ``tests/fixtures/diag-sink`` does.

Every token here is planted; none is a credential.
"""

import asyncio
import json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from oaf_kernel.context import TenantContext
from oaf_kernel.contracts.m01_identity import RunScope
from oaf_kernel.contracts.m09_orchestrator import (
    DefinitionRef,
    OperationIntent,
    OperationOutcome,
    ParentLink,
    PendingActionAnswer,
    PendingActionCreate,
    RunEvent,
    RunEventIn,
    StartRunRequest,
    StepResult,
    ToolPin,
)
from oaf_kernel.errors import ApiError
from oaf_kernel.fakes.clock import FakeClock
from oaf_kernel.fakes.m01_identity import FakeIdentity
from oaf_kernel.fakes.m09_orchestrator import (
    DIAG_TOOL_IDS,
    DIAGNOSTIC_DEFINITION,
    FakeOrchestrator,
    ToolUseSetting,
)
from oaf_kernel.ids import new_id
from oaf_kernel.pagination import DEFAULT_LIMIT, PageParams
from oaf_kernel.run_events import parse_cursor
from pydantic import ValidationError

API_URL = "http://relay.box.invalid:8081"
BROKER_URL = "http://broker.box.invalid:8080"
PROVIDER_BASE_URL = f"{BROKER_URL}/c/diag"
BROKER_TOKEN = "planted-broker-token"
# The public address an upload link names; the box must send the upload to the relay instead.
PUBLIC_URL = "https://public.example.invalid"

DAY = timedelta(days=1)
#: oaf-api's ``FORWARD_BODY_LIMIT``, written out here rather than imported from the box, so the
#: box's own bound is tested against the relay's and not against itself.
RELAY_BODY_LIMIT = 1024 * 1024


@dataclass
class Sink:
    """The diag-sink: effects applied, per idempotency key or reference."""

    applied: list[dict[str, Any]] = field(default_factory=list)
    by_key: dict[str, int] = field(default_factory=dict)
    by_ref: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The next effect call is applied and then answered with no response (a timeout).
    drop_next_answer: bool = False

    def count(self, key: str) -> int:
        return self.by_key.get(key, 0) + (1 if key in self.by_ref else 0)


class FakeApi:
    def __init__(self) -> None:
        self.clock = FakeClock()
        self.identity = FakeIdentity(self.clock.now)
        self.orchestrator = FakeOrchestrator(self.identity, self.clock)
        # The three pseudo-tools at the settings M09 *The diagnostic task* declares for them; in
        # oaf-orchestrator they are declared, against the fake they are planted.
        for tool_id in DIAG_TOOL_IDS:
            self.orchestrator.add_tool(
                ToolPin(
                    package=None,
                    package_version=None,
                    tool_id=tool_id,
                    schema_version=1,
                    identity_digest=None,
                ),
                ToolUseSetting(
                    effect="write_act",
                    approval_off=False,
                    safe_after_untrusted=False,
                    has_reconcile=tool_id == "diag.effect.reconcile",
                ),
            )
        self.tenant = new_id("ten")
        self.identity.set_tenant(self.tenant)
        self.admin = self._person("admin")
        self.approver = self._person("approver")
        self._tokens: dict[str, TenantContext] = {}
        self._keys = 0
        #: Virtual time, advanced only by ``sleep``.
        self.now = 0.0
        self._down_until: float | None = None
        self.refused_connections = 0
        #: Every request that reached the API (not refused by an outage), in order.
        self.requests: list[httpx.Request] = []
        #: Every event a box stored through ``appendRunEvents``, in order.
        self.received: list[RunEvent] = []
        self.sink = Sink()
        #: The next ``appendRunEvents`` is stored by M9 and its answer lost (a read timeout).
        self.lose_next_events_answer = False
        #: Called with each request that reaches the API, before it is answered.
        self.before_request: Callable[[httpx.Request], None] | None = None
        self.files: dict[str, bytes | None] = {}
        #: The file reserved under each ``write_key``.
        self.write_keys: dict[str, str] = {}
        #: How many file contents were downloaded.
        self.downloads = 0
        #: The next ``reportStepResult`` is recorded by M9 and its answer lost.
        self.lose_next_result_answer = False
        #: This many ``getStepWork`` answers come from an M9 that has no ``connection_id`` yet.
        self.m9_before_connection_id = 0
        self.transport = httpx.MockTransport(self._handle)

    # ------------------------------------------------------------------ set-up

    def _person(self, name: str) -> TenantContext:
        user = self.identity.add_user(f"{name}@planted.invalid", name)
        self.identity.add_member(user, self.tenant, "admin")
        _, ctx = self.identity.issue("session", self.tenant, user, DAY)
        assert ctx is not None
        return ctx

    async def start_workflow(self) -> str:
        """A published workflow run (P4-4b): its box steps come from ``assign_step``."""
        self._keys += 1
        request = StartRunRequest(
            definition=DefinitionRef(kind="workflow", id=new_id("wf"), version=1),
            input={},
            idempotency_key=f"idem-planted-{self._keys}",
        )
        run = await self.orchestrator.start_run(self.admin, request)
        return run.id

    async def start_diagnostic(self, actions: list[dict[str, Any]], **extra: Any) -> str:
        self._keys += 1
        request = StartRunRequest(
            definition=DIAGNOSTIC_DEFINITION,
            input={"actions": actions, **extra},
            idempotency_key=f"idem-planted-{self._keys}",
        )
        run = await self.orchestrator.start_run(self.admin, request)
        await self.identity.record_run_scope(
            self.admin,
            run.id,
            RunScope(
                version_ref="diagnostic:1",
                started_by=self.admin.actor.id,
                bound_connection_ids=frozenset(),
                providers=frozenset(),
                child_refs=frozenset({"diagnostic:1"}),
            ),
        )
        return run.id

    def claim(self, run_id: str) -> tuple[str, int]:
        """``oaf.claim_run()`` and the bearer value the runner writes to the box's token file."""
        ctx = self.orchestrator.claim(run_id)
        token = secrets.token_urlsafe(24)
        self._tokens[token] = ctx
        return token, self.orchestrator.current_fencing(run_id)

    def reclaim(self, run_id: str) -> tuple[str, int]:
        ctx = self.orchestrator.reclaim(run_id)
        token = secrets.token_urlsafe(24)
        self._tokens[token] = ctx
        return token, self.orchestrator.current_fencing(run_id)

    def box_files(self, run_dir: Path, run_id: str) -> dict[str, str]:
        """Claim the run, write its two files as the runner does, and return the box's env."""
        token, fencing = self.claim(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run_token").write_text(token)
        (run_dir / "fencing").write_text(str(fencing))
        return box_env(run_id)

    def expire_run_token(self, run_id: str) -> None:
        ctx = self.orchestrator.credential_of(run_id)
        assert ctx is not None
        self.identity.revoke_credential(ctx)

    async def approve(self, action_id: str) -> None:
        await self.orchestrator.answer_pending_action(
            self.approver, action_id, PendingActionAnswer(decision="approve")
        )

    def events(self, run_id: str) -> list[RunEvent]:
        return self.orchestrator.events(run_id)

    # ------------------------------------------------------------------ the outage

    def down_for(self, seconds: float) -> None:
        self._down_until = self.now + seconds

    def up(self) -> None:
        self._down_until = None

    @property
    def is_down(self) -> bool:
        return self._down_until is not None and self.now < self._down_until

    async def sleep(self, delay: float) -> None:
        """The sender's back-off: virtual time moves on, the loop gets a turn."""
        self.now += delay
        await asyncio.sleep(0)

    # ------------------------------------------------------------------ the transport

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.is_down:
            self.refused_connections += 1
            raise httpx.ConnectError("planted outage", request=request)
        self.requests.append(request)
        if self.before_request is not None:
            self.before_request(request)
        url = urlsplit(str(request.url))
        try:
            if f"{url.scheme}://{url.netloc}" == BROKER_URL:
                return self._broker(request, url.path)
            if f"{url.scheme}://{url.netloc}" != API_URL:
                return _json(404, {"error": {"code": "request.not_found"}})
            return await self._api(request, url.path)
        except ApiError as refused:
            return _json(refused.status, {"error": {"code": refused.code, "details": {}}})
        except ValidationError:
            return _json(400, {"error": {"code": "request.validation", "details": {}}})

    def _ctx(self, request: httpx.Request) -> TenantContext:
        header = request.headers.get("authorization", "")
        ctx = (
            self._tokens.get(header.removeprefix("Bearer "))
            if header.startswith("Bearer ")
            else None
        )
        if ctx is None or not self.identity.credential_is_live(ctx):
            raise ApiError("auth.unauthenticated", status=401)
        return ctx

    async def _api(self, request: httpx.Request, path: str) -> httpx.Response:
        parts = path.strip("/").split("/")
        method = request.method
        upload = parts[:2] == ["v1", "files"] and method == "PUT"
        if not upload and len(request.content) > RELAY_BODY_LIMIT:
            return _json(413, {"error": {"code": "request.too_large", "details": {}}})
        body: Any = json.loads(request.content) if request.content and not upload else None
        o = self.orchestrator
        if parts[:2] == ["v1", "files"] and method == "GET" and parts[3:] == ["content"]:
            # downloadFileContent: the signed link is the credential, never a bearer value.
            data = self.files.get(parts[2])
            if "authorization" in request.headers or "sig=" not in str(request.url):
                return _json(400, {"error": {"code": "file.link_invalid"}})
            if data is None:
                return _json(404, {"error": {"code": "file.not_found"}})
            self.downloads += 1
            return httpx.Response(200, content=data)
        if parts[:2] == ["v1", "files"] and method == "PUT" and len(parts) == 4:
            # uploadFileContent: the signed link is the credential, never a bearer value.
            if "authorization" in request.headers:
                return _json(400, {"error": {"code": "file.link_invalid"}})
            if parts[2] not in self.files or "sig=" not in str(request.url):
                return _json(400, {"error": {"code": "file.link_invalid"}})
            self.files[parts[2]] = request.content
            return _json(200, {"id": parts[2], "size": len(request.content)})
        ctx = self._ctx(request)
        if parts == ["v1", "files"] and method == "POST":
            write_key = body.get("write_key")
            if write_key is not None and write_key in self.write_keys:
                # One key, one file (M18, OpenAgenticFramework#655).
                file_id = self.write_keys[write_key]
                if self.files[file_id] is not None:
                    return _json(
                        409,
                        {
                            "error": {
                                "code": "file.already_uploaded",
                                "details": {"file_id": file_id},
                            }
                        },
                    )
            else:
                file_id = new_id("file")
                self.files[file_id] = None
                if write_key is not None:
                    self.write_keys[write_key] = file_id
            return _json(
                201,
                {
                    "file": {"id": file_id, "name": body["name"]},
                    "upload": {
                        "url": f"{PUBLIC_URL}/v1/files/{file_id}/content?link=l&secret=s&sig=g",
                        "expires_at": "2026-01-01T00:15:00Z",
                    },
                },
            )
        if parts[:2] == ["v1", "files"] and parts[3:] == ["download-link"] and method == "POST":
            if self.files.get(parts[2]) is None:
                return _json(404, {"error": {"code": "file.not_found"}})
            url = f"{PUBLIC_URL}/v1/files/{parts[2]}/content?link=l&secret=s&sig=g"
            return _json(200, {"url": url, "expires_at": "2026-01-01T00:15:00Z"})
        if parts == ["v1", "pending-actions"] and method == "POST":
            action = await o.create_pending_action(ctx, PendingActionCreate.model_validate(body))
            return _json(201, action.model_dump(mode="json"))
        if parts[:2] == ["v1", "pending-actions"] and len(parts) == 3 and method == "GET":
            return _json(200, (await o.get_pending_action(ctx, parts[2])).model_dump(mode="json"))
        if parts == ["v1", "runs"] and method == "POST":
            key = request.headers.get("idempotency-key")
            if not key:
                return _json(400, {"error": {"code": "request.validation"}})
            parent = body.get("parent_run_id")
            start = StartRunRequest(
                definition=DefinitionRef.model_validate(body["definition"]),
                input=body["input"],
                parent=None
                if parent is None
                else ParentLink(run_id=parent, awaited=bool(body.get("awaited", True))),
                idempotency_key=key,
            )
            return _json(202, (await o.start_run(ctx, start)).model_dump(mode="json"))
        if parts[:2] != ["v1", "runs"] or len(parts) < 3:
            return _json(404, {"error": {"code": "request.not_found"}})
        run_id = parts[2]
        rest = parts[3:]
        if rest == [] and method == "GET":
            return _json(200, (await o.get_run(ctx, run_id)).model_dump(mode="json"))
        if rest == ["events"] and method == "GET":
            query = dict(request.url.params)
            after = parse_cursor(query["after"]) if "after" in query else None
            batch = await o.read_events(ctx, run_id, after, int(query.get("limit", "50")))
            return _json(200, batch.model_dump(mode="json"))
        if rest == ["events"] and method == "POST":
            stored = await o.append_events(
                ctx,
                run_id,
                body["fencing"],
                [RunEventIn.model_validate(e) for e in body["events"]],
            )
            self.received.extend(stored)
            if self.lose_next_events_answer:
                # M9 stored the batch; the answer never reaches the box.
                self.lose_next_events_answer = False
                raise httpx.ReadTimeout("planted lost answer", request=request)
            return _json(200, {"items": [{"id": e.id, "seq": e.seq} for e in stored]})
        if rest == ["step-work"] and method == "POST":
            key = request.headers.get("idempotency-key")
            if not key:
                return _json(400, {"error": {"code": "request.validation"}})
            assignment = await o.get_step_work(ctx, run_id, body["fencing"], key)
            if assignment is None:
                return httpx.Response(204)
            # As M9's door: a box that does not say it reads ``connection_id`` is not sent it.
            older = request.headers.get("step-connection") != "named"
            left_out = {"connection_id"} if older or self.m9_before_connection_id > 0 else None
            self.m9_before_connection_id -= 1
            return _json(200, assignment.model_dump(mode="json", by_alias=True, exclude=left_out))
        if len(rest) == 3 and rest[0] == "steps" and rest[2] == "result" and method == "POST":
            await o.report_step_result(
                ctx, run_id, rest[1], body["fencing"], StepResult.model_validate(body["result"])
            )
            if self.lose_next_result_answer:
                self.lose_next_result_answer = False
                raise httpx.ReadTimeout("planted lost answer", request=request)
            return httpx.Response(204)
        if rest == ["operations"] and method == "POST":
            decision = await o.begin_operation(
                ctx, OperationIntent.model_validate({"run_id": run_id, **body})
            )
            return _json(200, decision.model_dump(mode="json"))
        if len(rest) == 2 and rest[0] == "operations" and method == "PUT":
            entry = await o.complete_operation(
                ctx, rest[1], body["fencing"], OperationOutcome.model_validate(body["outcome"])
            )
            return _json(200, entry.model_dump(mode="json"))
        if len(rest) == 2 and rest[0] == "operations" and method == "GET":
            return _json(200, (await o.get_operation(ctx, rest[1])).model_dump(mode="json"))
        if len(rest) == 1 and rest[0] == "operations" and method == "GET":
            # M09 listRunOperations (oaf-kernel#253), answered by the kernel's own fake so the
            # shape a resumed box pages through is the contract's and not this file's guess.
            # REPEATED, as the public door declares it (`list[LedgerState]` under `Query()`).
            # This used to `split(",")` to match a client that joined them, which made the pair
            # agree with each other and with nothing else (oaf-box#51).
            asked = request.url.params.get_list("states")
            page = await o.list_run_operations(
                ctx,
                ctx.actor.id,
                frozenset(asked) if asked else None,
                PageParams(
                    limit=int(request.url.params.get("limit") or DEFAULT_LIMIT),
                    cursor=request.url.params.get("cursor"),
                ),
            )
            return _json(200, page.model_dump(mode="json"))
        return _json(404, {"error": {"code": "request.not_found"}})

    def _broker(self, request: httpx.Request, path: str) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {BROKER_TOKEN}":
            return _json(401, {"error": {"code": "broker.token_invalid"}})
        if not path.startswith("/c/diag/"):
            return _json(403, {"error": {"code": "broker.unbound"}})
        route_path = path.removeprefix("/c/diag")
        if request.method == "POST" and not _names_a_model(request.content):
            # The real broker's rule on a provider route (oaf-runner#64, steps.py): every POST is
            # a model call and must name its model at the top of a JSON body, or it is refused
            # before it is forwarded -- what cannot be checked is not sent. The diag route is a
            # provider route, so this holds for the pseudo-tools' effects too.
            return _json(403, {"error": {"code": "broker.model_not_pinned"}})
        if route_path == "/models" and request.method == "GET":
            return _json(200, {"data": [{"id": "diag"}]})
        if route_path == "/chat/completions" and request.method == "POST":
            return _json(200, {"choices": [], "usage": {"input_tokens": 3, "output_tokens": 1}})
        if route_path == "/diag/effects" and request.method == "POST":
            body = json.loads(request.content)
            key = request.headers.get("idempotency-key")
            ref = request.headers.get("x-diag-effect-ref")
            record = {"tool": body["tool"], "args": body["args"]}
            if key is not None:
                if key not in self.sink.by_key:
                    self.sink.by_key[key] = 1
                    self.sink.applied.append(record)
            else:
                self.sink.applied.append(record)
                if ref is not None:
                    self.sink.by_ref[ref] = record
            if self.sink.drop_next_answer:
                self.sink.drop_next_answer = False
                raise httpx.ReadTimeout("planted timeout", request=request)
            return _json(200, {"applied": True})
        if route_path.startswith("/diag/effects/") and request.method == "GET":
            ref = route_path.removeprefix("/diag/effects/")
            if ref in self.sink.by_ref:
                return _json(200, {"exists": True})
            return _json(404, {"error": {"code": "diag.effect_not_found"}})
        return _json(404, {"error": {"code": "request.not_found"}})


def box_env(run_id: str) -> dict[str, str]:
    return {
        "OAF_RUN_ID": run_id,
        "OAF_API_URL": API_URL,
        "OAF_BROKER_URL": BROKER_URL,
        "OAF_BROKER_TOKEN": BROKER_TOKEN,
        "OAF_PROVIDER_BASE_URL": PROVIDER_BASE_URL,
    }


def _names_a_model(content: bytes) -> bool:
    """Whether a request body is a JSON object naming a ``model`` string at its top level: the
    broker's test for a provider-route POST it may forward (oaf-runner ``steps._body_model``)."""
    try:
        document = json.loads(content) if content else None
    except ValueError:
        return False
    return isinstance(document, dict) and isinstance(document.get("model"), str)


def _json(status: int, body: Mapping[str, Any]) -> httpx.Response:
    return httpx.Response(status, json=dict(body))
