# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``BoxClient``: the box-facing public operations, through the API relay, under the run token.

The box calls only these (M10 *The box agent*): ``getRun``, ``listRunEvents``, ``appendRunEvents``,
``beginOperation``, ``completeOperation``, ``getOperation``, ``createPendingAction``,
``getPendingAction``, ``startRun`` for its pinned children, ``createFile`` +
``uploadFileContent``, ``createDownloadLink`` + ``downloadFileContent`` for the run's own files,
and, in a workflow box, ``getStepWork`` and ``reportStepResult`` (P4-4b). Paths and bodies are
M09 section 3's and M18's tables.

Rules this module keeps:

* **The run token on every call, and the claim's fencing on every call whose contract carries
  it** (``appendRunEvents``, ``beginOperation``, ``completeOperation``, ``getStepWork``,
  ``reportStepResult``; M09 *Run credentials*). The
  others carry no fencing field in their contract, and a request body with an unknown field is
  refused, so none is invented here.
* **Stop at once** (repo rule 10). The first ``run_operation.stale_fencing`` or
  ``auth.unauthenticated`` answer is remembered; every later call raises it again **without sending
  anything**, so a box of a superseded claim cannot report one more event.
* **Never the broker token on the API, never the run token on the broker** (ADR 0019 rule 2; the
  relay refuses a request carrying the broker token).
* **No redirect is followed, no proxy setting is read** (``trust_env=False``): the box reaches the
  relay and the broker and nothing else.
* **No secret in an error.** An ``httpx`` exception renders its request; only its type name is kept.
"""

import hashlib
import json
import sys
from collections.abc import Collection, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx
from oaf_kernel.contracts.m09_orchestrator import (
    STEP_CONNECTION_HEADER,
    STEP_CONNECTION_NAMED,
    LedgerDecision,
    OperationOutcome,
    PendingActionCreate,
    ProposedCall,
    StepAssignment,
    StepResult,
    ToolPin,
)

from oaf_box.agent.errors import (
    BoxStop,
    NoBrokerRoute,
    Refused,
    StaleFencing,
    TokenExpired,
    Unreachable,
)
from oaf_box.agent.tokens import BoxTokens

__all__ = [
    "DEFAULT_TIMEOUT_S",
    "EVENT_PAGE",
    "BoxClient",
    "MAX_REQUEST_BODY_BYTES",
    "FileTooLarge",
    "args_digest",
    "new_http_client",
]

#: How long one API call may take before it counts as unreachable.
DEFAULT_TIMEOUT_S = 30.0
#: ``listRunEvents`` page size (M09 ``MAX_LIMIT`` is 200).
EVENT_PAGE = 200
# A run's own stream, read on (re)start, is bounded: this many pages is far past any diagnostic run.
_MAX_EVENT_PAGES = 500

#: The longest request body the API relay forwards (oaf-api's ``FORWARD_BODY_LIMIT``); a longer
#: one is refused with 413 ``request.too_large``. File content goes to its upload link, which is
#: streamed and not held to this.
MAX_REQUEST_BODY_BYTES = 1024 * 1024

# Answers that mean "try again later" rather than "no".
_RETRYABLE = frozenset({408, 425, 429, 500, 502, 503, 504})


def new_http_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """The one ``httpx`` client a box uses: no redirects, no proxy or netrc from the environment."""
    return httpx.AsyncClient(
        transport=transport,
        timeout=DEFAULT_TIMEOUT_S,
        follow_redirects=False,
        trust_env=False,
    )


def args_digest(args: Mapping[str, Any]) -> str:
    """SHA-256 of the arguments' canonical JSON, the ``args_digest`` of an ``OperationIntent``."""
    canonical = json.dumps(
        args, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class FileTooLarge(Exception):
    """A run file is longer than the caller allowed; nothing past the bound was kept."""

    def __init__(self, file_id: str) -> None:
        super().__init__(f"file {file_id} is over the size this box reads")
        self.file_id = file_id


def _envelope(response: httpx.Response) -> dict[str, Any] | None:
    """The platform's error envelope, parsed **once**.

    A review round noted the first version parsed the body twice -- once for the code and once for
    the details -- which doubles the cost on a large body and gives a second chance to a
    ``RecursionError`` on a deep one. Neither was caught, so the caller would have got that raw
    rather than a ``Refused``; the parse happens once and both fields come off the result.
    """
    try:
        error = response.json()["error"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return error if isinstance(error, dict) else None


def _error_code(envelope: dict[str, Any] | None) -> str | None:
    code = (envelope or {}).get("code")
    return code if isinstance(code, str) and code else None


_MAX_PART = 60
_MAX_PATHS = 12


def error_field_paths(details: Any) -> tuple[tuple[str, ...], int, bool]:
    """The field paths a validation refusal names, how many entries could not be read, and
    whether ``details`` itself could not be read.

    **Three values, each meaning one thing.** A count folded into the list as text is
    indistinguishable from a path -- a real ``loc`` could produce ``and 2 more`` -- and an entry
    this function could not read is not the same fact as a ``details`` it could not open at all.
    **It does not cap the list**: a path it read is not an entry it failed to read, and reporting
    the thirteenth readable path as unreadable would be a false statement about the refusal. The
    caller caps for display and says so in its own words.

    **Why this exists.** The platform's HTTP validation handler answers ``request.validation`` with
    ``details={"errors": [...]}``, each entry a pydantic error: ``loc`` (the path to the offending
    field), ``msg``, ``input`` and sometimes ``ctx``. An engine maps that code to
    ``engine.llm_error`` and writes the code alone, so a live assistant build failed three times
    saying ``the model call failed: request.validation`` and three sessions across three
    repositories could not say which field -- the api logged no 422, the broker logs nothing, and a
    box is removed with its run.

    **``loc`` only.** ``msg`` renders the offending value (pydantic writes ``input_value=`` into
    it) and ``input`` IS the value, so neither is safe to print from a box whose output reaches a
    log somebody reads. A path is the actionable part and a field name is not a secret.

    **Nothing here may raise.** This runs on the error path of every refusal a box makes, where an
    exception replaces a real refusal with a crash. ``details`` is whatever the other side sent, so
    every read of it is guarded: a ``Mapping`` may be a hostile subclass whose ``get`` raises, a
    ``loc`` may be a container whose ``__iter__`` raises, and a part may be an ``int`` whose
    decimal form is enormous.
    """
    paths: list[str] = []
    unreadable = 0
    try:
        entries = details.get("errors") if isinstance(details, Mapping) else None
        if not isinstance(entries, list):
            return (), 0, False
        for entry in entries:
            try:
                loc = entry.get("loc") if isinstance(entry, Mapping) else None
                # A str is iterable, so it would decompose into characters: require a real sequence
                # and reject str and bytes explicitly.
                if isinstance(loc, (str, bytes)) or not isinstance(loc, (list, tuple)):
                    unreadable += 1
                    continue
                parts = list(loc)
                if not parts:
                    unreadable += 1
                    continue
                said: list[str] = []
                for part in parts:
                    if type(part) is str:
                        said.append(part[:_MAX_PART])
                    elif type(part) is int and not isinstance(part, bool):
                        text = str(part)
                        if len(text) > _MAX_PART:
                            said = []
                            break
                        said.append(text)
                    else:
                        said = []
                        break
                if len(said) != len(parts):
                    unreadable += 1
                    continue
                paths.append("/".join(said))
            except Exception:  # noqa: BLE001 - a diagnostic may not become the failure
                unreadable += 1
    except Exception:  # noqa: BLE001 - as above, for the outer reads
        return tuple(paths), unreadable, True
    return tuple(paths), unreadable, False


def _error_details(envelope: dict[str, Any] | None) -> dict[str, Any] | None:
    """The refusal's ``details``, which say **which field** the platform refused.

    This box kept only ``code``. The platform had been naming the field all along -- M09's ledger
    answers ``request.validation`` with ``details={"field": "step_id"}`` or
    ``{"field": "tool"}``, and the box dropped it, so every refusal arrived as a bare code and an
    assistant run that could not publish an agent gave no reason anybody could act on
    (oaf-box#47).

    **What this does and does not establish.** Only a mapping is kept, and it is returned as it
    arrived. Note that ``ApiError`` normalises ``None`` to ``{}`` itself, so a caller cannot tell
    "no details" from "empty details" either way -- a review round asked for that distinction to be
    preserved, and it is not observable. Everything in it is attacker-influenced -- it is the
    answering service's own body, and JSON can carry strings, numbers, lists and nested objects of
    any size or depth. JSON cannot
    carry an object with a hostile ``__str__``, because a decoder builds only built-in types, but
    **nothing here sanitises it**. What may be printed is decided by
    ``oaf_engines.harness.main._as_line``, which admits a key or value by provenance and counts what
    it withholds. This only stops the field being discarded before it gets there, and must not be
    relied on as a sanitiser.
    """
    details = (envelope or {}).get("details")
    return details if isinstance(details, dict) else None


def _where(response: httpx.Response) -> str | None:
    """``<METHOD> <path>`` of the request ``response`` answers: never the query, which can carry a
    signed link's secret. ``None`` when httpx recorded no request (a response built without one)."""
    try:
        method, path = response.request.method, response.request.url.path
    except RuntimeError:
        return None
    if path.startswith("/v1/files/"):
        # A signed file link may carry its credential in a later segment: keep the file id.
        path = "/".join(path.split("/")[:4]) + "/…"
    return f"{method} {path}"


class BoxClient:
    """The public API as one run's box sees it."""

    def __init__(self, tokens: BoxTokens, http: httpx.AsyncClient) -> None:
        self.tokens = tokens
        self.run_id = tokens.run_id
        self.fencing = tokens.fencing
        self._http = http
        #: The stop answer, once one came back; every later call raises it unsent.
        self.stopped: BoxStop | None = None
        #: Set only once M9 answered that the run now waits for a person or a child (a
        #: ``createPendingAction`` it accepted, an ``await_approval`` decision, an awaited child it
        #: started). A run that waits without a box has its claim dropped and its credential
        #: revoked (M09 *Waiting*), so a refusal of the token after that is the wait, not an
        #: expired token (see ``main``). Never set before the answer.
        self.waiting = False
        from oaf_box.agent.events import EventSender

        self.events: EventSender = EventSender(self)

    def __repr__(self) -> str:
        return f"BoxClient(run_id={self.run_id!r}, fencing={self.fencing!r})"

    # ------------------------------------------------------------------ transport

    def _stop(self, stop: BoxStop) -> BoxStop:
        if self.stopped is None:
            self.stopped = stop
        return self.stopped

    async def _api(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: Mapping[str, str | int | Sequence[str]] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """One call to ``<OAF_API_URL><path>`` with the run token; the decoded JSON answer."""
        answer, _ = await self.call(method, path, body=body, params=params, headers=headers)
        return answer

    async def call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: Mapping[str, str | int | Sequence[str]] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[Any, str | None]:
        """One public operation through the relay with the run token: the decoded JSON answer and
        the ``X-Request-ID`` the API gave it (the reference an assistant change is recorded by,
        M15 R19). Refusals raise as ``_api`` does; a caller's ``Authorization`` is never sent."""
        if self.stopped is not None:
            raise self.stopped
        sent = {k: v for k, v in (headers or {}).items() if k.lower() != "authorization"}
        sent["Authorization"] = f"Bearer {self.tokens.run_token.get_secret_value()}"
        response = await self._send(
            method, f"{self.tokens.api_url}{path}", body=body, params=params, headers=sent
        )
        answer = self._answer(response)
        request_id = response.headers.get("x-request-id")
        return answer, request_id if request_id else None

    async def _send(
        self,
        method: str,
        url: str,
        *,
        body: Any = None,
        content: bytes | None = None,
        params: Mapping[str, str | int | Sequence[str]] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        try:
            return await self._http.request(
                method, url, json=body, content=content, params=params, headers=headers
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as failure:
            # No connection was made, so the request never reached the API.
            raise Unreachable(0, type(failure).__name__, maybe_delivered=False) from None
        except httpx.HTTPError as failure:
            raise Unreachable(0, type(failure).__name__) from None

    def _answer(self, response: httpx.Response) -> Any:
        if response.status_code < 400:
            if response.status_code == 204 or not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                not_json = Unreachable(response.status_code, "body is not JSON")
                not_json.where = _where(response)
                raise not_json from None
        envelope = _envelope(response)
        code = _error_code(envelope)
        if code == "run_operation.stale_fencing":
            raise self._stop(StaleFencing())
        if code == "auth.unauthenticated" or (code is None and response.status_code == 401):
            raise self._stop(TokenExpired())
        if response.status_code in _RETRYABLE or code is None:
            unreachable = Unreachable(response.status_code, code or "no error envelope", code=code)
            unreachable.where = _where(response)
            raise unreachable
        details = _error_details(envelope)
        # Say which fields a validation refusal named, on the box's own stderr. Not onto the run:
        # what reaches a customer-visible line is the engine's decision by provenance, and this is
        # the box's log, which is where somebody debugging a 400 looks first.
        # Print it whether or not it names fields. A printer that only speaks when `errors` is
        # present is silent on the refusal that started this: three live builds reported
        # `request.validation` with no details at all, and "named no fields" is the fact that
        # tells the next reader to stop looking for a schema. Method and path, never the body.
        #
        # The whole diagnostic is guarded. It runs on the error path of every refusal, and a
        # diagnostic that raises there replaces a real refusal with a crash -- including
        # `response.request`, which httpx leaves unset on a response built without one.
        try:
            paths, unreadable, opaque = error_field_paths(details)
            shown = paths[:_MAX_PATHS]
            named = ", ".join(shown) if shown else "no fields"
            # Each clause is a different fact: more paths exist than one log line should carry,
            # some entries could not be read, or `details` could not be opened at all.
            if len(paths) > len(shown):
                named += f" (+{len(paths) - len(shown)} more not shown)"
            if unreadable:
                named += f" (+{unreadable} unreadable)"
            if opaque:
                named += " (details unreadable)"
            try:
                where = f"{response.request.method} {response.request.url.path}"
            except RuntimeError:
                where = "an unrecorded request"
            print(
                f"oaf-box: {code} ({response.status_code}) from {where} named {named}",
                file=sys.stderr,
                flush=True,
            )
        except Exception:  # noqa: BLE001 - the refusal below is what the caller needs
            pass
        refused = Refused(code, status=response.status_code, details=details)
        refused.where = _where(response)
        raise refused

    # ------------------------------------------------------------------ runs and events

    async def get_run(self, run_id: str | None = None) -> dict[str, Any]:
        """``getRun``: this box's own run unless ``run_id`` names another it may see."""
        answer = await self._api("GET", f"/v1/runs/{run_id or self.run_id}")
        if not isinstance(answer, dict):
            raise Unreachable(200, "getRun answered no run")
        return answer

    async def list_run_events(
        self, after: str | None = None, limit: int = EVENT_PAGE
    ) -> tuple[list[dict[str, Any]], bool]:
        """``listRunEvents``: one page of this run's events after ``after`` and the reset flag."""
        params: dict[str, str | int] = {"limit": limit}
        if after is not None:
            params["after"] = after
        answer = await self._api("GET", f"/v1/runs/{self.run_id}/events", params=params)
        try:
            items, reset = answer["items"], answer.get("reset", False)
        except (KeyError, TypeError):
            raise Unreachable(200, "listRunEvents answered no items") from None
        if not isinstance(items, list):
            raise Unreachable(200, "listRunEvents answered no items")
        return items, bool(reset)

    async def read_own_events(self) -> list[dict[str, Any]]:
        """Every event of this run, in order: a box may read its own run's events (P2-G32).

        A ``reset`` (the stream's epoch changed) starts the read again from the beginning."""
        events: list[dict[str, Any]] = []
        after: str | None = None
        for _ in range(_MAX_EVENT_PAGES):
            items, reset = await self.list_run_events(after)
            if reset:
                events, after = [], None
                continue
            events.extend(items)
            if len(items) < EVENT_PAGE:
                return events
            last = items[-1]
            after = f"{last['epoch']}.{last['seq']}"
        raise Unreachable(200, "the run's event stream did not end")

    async def append_events(self, events: list[dict[str, Any]]) -> list[str]:
        """``appendRunEvents`` with the claim's fencing; the ids of the events M9 stored."""
        answer = await self._api(
            "POST",
            f"/v1/runs/{self.run_id}/events",
            body={"fencing": self.fencing, "events": events},
        )
        try:
            items = answer["items"]
        except (KeyError, TypeError):
            raise Unreachable(200, "appendRunEvents answered no items") from None
        if not isinstance(items, list) or len(items) > len(events):
            raise Unreachable(200, "appendRunEvents answered a different count")
        try:
            return [str(item["id"]) for item in items]
        except (KeyError, TypeError):
            raise Unreachable(200, "appendRunEvents answered no event ids") from None

    # ------------------------------------------------------------------ operation ledger

    async def begin_operation(
        self,
        step_id: str,
        item_index: int,
        tool: ToolPin,
        digest: str,
        proposed_call: ProposedCall | None = None,
    ) -> LedgerDecision:
        """``beginOperation``: M9 decides; the box follows (repo rule 6).

        **``proposed_call`` is the call itself, and this body is built by hand** — which is how it
        went missing (oaf-orchestrator#135). The engine put the call on its ``OperationIntent``, the
        kernel declared the field, M9 stored and served it, and the live run still showed
        ``proposed_call`` NULL on **every** ledger row: these five keys are the whole request, so a
        field the signature does not name never leaves the box.

        That is the same fault as a re-declared model, one layer in and invisible to a grep for the
        contract type: a **hand-built request body** drops anything it does not mention, silently
        and with nothing failing. Four implementers were enumerated for the rollout; this was the
        fifth.

        ``None`` for a call whose approval is off -- nothing can strand what is never gated -- and
        from a caller that does not send it, so an older engine against this client is unchanged.
        """
        body: dict[str, Any] = {
            "step_id": step_id,
            "item_index": item_index,
            "tool": tool.model_dump(mode="json"),
            "fencing": self.fencing,
            "args_digest": digest,
        }
        if proposed_call is not None:
            # Omitted entirely rather than sent as null: M9's models are ``extra="forbid"``, so a
            # key an older reader does not know is refused rather than ignored.
            body["proposed_call"] = proposed_call.model_dump(mode="json")
        answer = await self._api("POST", f"/v1/runs/{self.run_id}/operations", body=body)
        return LedgerDecision.model_validate(answer)

    async def complete_operation(self, key: str, outcome: OperationOutcome) -> dict[str, Any]:
        """``completeOperation`` with the claim's fencing."""
        answer = await self._api(
            "PUT",
            f"/v1/runs/{self.run_id}/operations/{key}",
            body={"fencing": self.fencing, "outcome": outcome.model_dump(mode="json")},
        )
        return answer if isinstance(answer, dict) else {}

    async def get_operation(self, key: str) -> dict[str, Any]:
        answer = await self._api("GET", f"/v1/runs/{self.run_id}/operations/{key}")
        return answer if isinstance(answer, dict) else {}

    async def list_run_operations(
        self,
        cursor: str | None = None,
        *,
        states: Collection[str] | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """One page of this run's ledger operations (M09 ``listRunOperations``).

        **What a resumed box needs it for.** It knows only the item indexes its own ``oaf.write``
        markers name, and a marker is written after ``beginOperation`` returns the key -- so a box
        that died in that window left an index its successor cannot see and will collide with,
        which is the phase 3 agents blocker (oaf-engines#42).

        **Everything here is fail-closed, because the caller takes its next item index past what
        this returns.** A page it wrongly reads as the last one puts it back on a taken index with
        nothing looking wrong, and the effect happens twice. So:

        * ``next_cursor`` must be **present**, even as ``null``. A missing key and an explicit
          ``null`` are not the same claim: one says "no more pages", the other says nothing, and
          treating the second as the first is precisely the duplicated write. An answer without the
          key raises.
        * every row is validated here, not left to the caller. A row that is not an object, or
          whose ``item_index`` is not an integer, raises -- a caller skipping such a row would
          quietly miss an occupied index.
        * ``limit`` must be positive if given. Page length is never evidence of completion either
          way.

        An answer this cannot read is ``Unreachable``, never an empty page: "I could not read it" is
        not "there is nothing there", and here those two differ by a duplicated effect.
        """
        if limit is not None and limit < 1:
            raise ValueError(f"list_run_operations needs a positive limit, not {limit!r}")
        params: dict[str, str | int | Sequence[str]] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if states is not None:
            asked = sorted(states)
            if not asked:
                # An empty set means "match nothing" in process and is not expressible over HTTP:
                # a blank ``?states=`` is one value, and not a valid state. Refused here rather
                # than sent, so a caller cannot ask for something the door cannot mean.
                raise ValueError("list_run_operations states must name at least one state")
            # REPEATED, not comma-joined: the door declares
            # ``states: Annotated[list[LedgerState] | None, Query()]``, so a comma-joined value is
            # one invalid state and answers 422. An earlier version joined them, and the test
            # agreed with it because the fake api split on the comma -- both sides mine, neither
            # the door's (oaf-box#51).
            params["states"] = asked
        if limit is not None:
            params["limit"] = limit
        answer = await self._api("GET", f"/v1/runs/{self.run_id}/operations", params=params or None)
        if not isinstance(answer, dict):
            raise Unreachable(200, "listRunOperations answered no page")
        rows = answer.get("items")
        if not isinstance(rows, list):
            raise Unreachable(200, "listRunOperations answered no items")
        for row in rows:
            if not isinstance(row, dict) or type(row.get("item_index")) is not int:
                raise Unreachable(200, "listRunOperations answered a row with no item index")
        if "next_cursor" not in answer:
            # Absence is not an answer. See the docstring: this is the duplicated-write case.
            raise Unreachable(200, "listRunOperations answered without a next_cursor field")
        nxt = answer["next_cursor"]
        if nxt is not None and (type(nxt) is not str or not nxt):
            raise Unreachable(200, "listRunOperations answered a cursor that is not a string")
        return answer

    # ------------------------------------------------------------------ pending actions

    async def create_pending_action(self, request: PendingActionCreate) -> dict[str, Any]:
        answer = await self._api(
            "POST", "/v1/pending-actions", body=request.model_dump(mode="json", exclude_none=True)
        )
        if not isinstance(answer, dict) or not isinstance(answer.get("id"), str):
            raise Unreachable(201, "createPendingAction answered no action")
        return answer

    async def get_pending_action(self, action_id: str) -> dict[str, Any]:
        answer = await self._api("GET", f"/v1/pending-actions/{action_id}")
        if not isinstance(answer, dict):
            raise Unreachable(200, "getPendingAction answered no action")
        return answer

    # ------------------------------------------------------------------ children and files

    async def start_child(
        self,
        definition: Mapping[str, Any],
        child_input: Mapping[str, Any],
        *,
        awaited: bool,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """``startRun`` of a child this run's version pins; the key makes a repeat the same run."""
        answer = await self._api(
            "POST",
            "/v1/runs",
            body={
                "definition": dict(definition),
                "input": dict(child_input),
                "parent_run_id": self.run_id,
                "awaited": awaited,
            },
            headers={"Idempotency-Key": idempotency_key},
        )
        if not isinstance(answer, dict) or not isinstance(answer.get("id"), str):
            raise Unreachable(202, "startRun answered no run")
        return answer

    async def save_file(
        self, name: str, content_type: str, data: bytes, write_key: str | None = None
    ) -> str:
        """``createFile`` owned by this run, then ``uploadFileContent`` on the link it returned.

        With a ``write_key`` the run has one file per key (M18, OpenAgenticFramework#655):
        ``file.already_uploaded`` from ``createFile`` is the file an earlier attempt stored, and its
        id is the answer. The same code from the upload is a refusal like any other: M18 answers it
        for a file that is only claimed.

        The upload is sent to the relay, never to the address in the link: only its path and query
        are kept, so a link can name no other host. It carries no bearer credential (the signed
        link is the credential, M18 R27)."""
        body: dict[str, Any] = {
            "owner": {"kind": "run", "id": self.run_id},
            "name": name,
            "content_type": content_type,
            "size": len(data),
        }
        if write_key is not None:
            body["write_key"] = write_key
        try:
            answer = await self._api("POST", "/v1/files", body=body)
        except Refused as refused:
            stored = (refused.details or {}).get("file_id")
            if (
                write_key is None
                or refused.code != "file.already_uploaded"
                or not isinstance(stored, str)
            ):
                raise
            return stored
        try:
            file_id = answer["file"]["id"]
            link = urlsplit(answer["upload"]["url"])
        except (KeyError, TypeError, ValueError):
            raise Unreachable(201, "createFile answered no upload link") from None
        if not isinstance(file_id, str) or not link.path.startswith("/v1/files/"):
            raise Unreachable(201, "createFile answered no upload link")
        if self.stopped is not None:
            raise self.stopped
        target = f"{self.tokens.api_url}{link.path}" + (f"?{link.query}" if link.query else "")
        response = await self._send(
            "PUT", target, content=data, headers={"Content-Type": content_type}
        )
        self._answer(response)
        return file_id

    async def read_file(self, file_id: str, max_bytes: int) -> bytes:
        """``createDownloadLink`` for a file of this run, then ``downloadFileContent`` on it.

        As with uploads, the link's path and query are sent to the relay and never to the host it
        names, with no bearer credential. A body longer than ``max_bytes`` is refused while it is
        read, so an answer cannot make the box hold more than that."""
        answer = await self._api("POST", f"/v1/files/{file_id}/download-link")
        try:
            link = urlsplit(answer["url"])
        except (KeyError, TypeError, ValueError):
            raise Unreachable(200, "createDownloadLink answered no link") from None
        if not link.path.startswith(f"/v1/files/{file_id}/"):
            raise Unreachable(200, "createDownloadLink answered no link")
        if self.stopped is not None:
            raise self.stopped
        target = f"{self.tokens.api_url}{link.path}" + (f"?{link.query}" if link.query else "")
        try:
            async with self._http.stream("GET", target) as response:
                if response.status_code >= 400:
                    await response.aread()
                    self._answer(response)
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise FileTooLarge(file_id)
                    chunks.append(chunk)
        except (httpx.ConnectError, httpx.ConnectTimeout) as failure:
            raise Unreachable(0, type(failure).__name__, maybe_delivered=False) from None
        except httpx.HTTPError as failure:
            raise Unreachable(0, type(failure).__name__) from None
        return b"".join(chunks)

    # ------------------------------------------------------------------ memory between runs

    async def read_memory(self, key: str) -> dict[str, Any]:
        """``readMemory``: what this run's workflow or agent keeps under ``key``."""
        answer = await self._api("GET", "/v1/memory", params={"key": key})
        if not isinstance(answer, dict):
            raise Unreachable(200, "readMemory answered no entry")
        return answer

    async def save_memory(self, key: str, text: str) -> dict[str, Any]:
        """``saveMemory``: keep ``text`` under ``key`` in place of what was there."""
        answer = await self._api("PUT", "/v1/memory", body={"key": key, "text": text})
        if not isinstance(answer, dict):
            raise Unreachable(200, "saveMemory answered no entry")
        return answer

    # ------------------------------------------------------------------ step work (workflow box)

    async def get_step_work(self, idempotency_key: str) -> StepAssignment | None:
        """``getStepWork``: the next box step, or ``None`` (204). A repeat with the same key at the
        same fencing answers the same assignment (P4S-18).

        The header says this box reads ``connection_id``. An answer without it is from an M9 of
        before the field, which an upgrade has not replaced yet: ``Unreachable``, so the caller asks
        again with the same key and the step is never run unchecked."""
        answer = await self._api(
            "POST",
            f"/v1/runs/{self.run_id}/step-work",
            body={"fencing": self.fencing},
            headers={
                "Idempotency-Key": idempotency_key,
                STEP_CONNECTION_HEADER: STEP_CONNECTION_NAMED,
            },
        )
        if answer is None:
            return None
        if isinstance(answer, dict) and "connection_id" not in answer:
            raise Unreachable(200, "getStepWork answered a step that does not name its connection")
        return StepAssignment.model_validate(answer)

    def _step_result_body(self, result: StepResult) -> dict[str, Any]:
        return {"fencing": self.fencing, "result": result.model_dump(mode="json", by_alias=True)}

    def step_result_bytes(self, result: StepResult) -> int:
        """The size of the body ``report_step_result`` sends for ``result``, encoded as httpx
        encodes a JSON body."""
        return len(
            json.dumps(
                self._step_result_body(result),
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        )

    async def report_step_result(self, step_id: str, result: StepResult) -> None:
        """``reportStepResult`` with the claim's fencing."""
        await self._api(
            "POST",
            f"/v1/runs/{self.run_id}/steps/{step_id}/result",
            body=self._step_result_body(result),
        )

    # ------------------------------------------------------------------ the broker

    async def broker(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """One call to the run's provider route under the broker, with the broker token.

        ``path`` is relative to ``OAF_PROVIDER_BASE_URL`` (``<broker>/c/<route>``). The answer is
        returned as it came: a broker refusal is an answer, not a transport failure."""
        base = self.tokens.provider_base_url
        if base is None or self.tokens.broker_token is None:
            raise NoBrokerRoute("this box has no provider route under the broker")
        sent = {"Authorization": f"Bearer {self.tokens.broker_token.get_secret_value()}"}
        sent.update(headers or {})
        return await self._send(method, f"{base}{path}", body=body, headers=sent)
