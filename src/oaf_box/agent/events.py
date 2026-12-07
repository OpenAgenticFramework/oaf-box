# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``EventSender``: the run's events, in order, in batches, across an API outage.

``emit`` queues one box-reportable event and returns at once; one background task sends the queue
head in batches of at most 50 (``appendRunEvents``), and ``flush`` waits until everything queued
was stored. Properties it keeps (M10 *The box agent*, P2-1b):

* **In order, once each.** One sender, one batch in flight, and a batch leaves the queue only when
  M9 answered that it stored it, or when the box read back that it did. ``appendRunEvents`` has no
  idempotency key (M09 section 3: ``{fencing, events}``, ``RunEventIn`` forbids extra fields), so a
  batch whose request may have reached M9 and whose answer was lost (a read timeout, a 5xx) is
  never simply sent again: the sender first reads the run's own events (``listRunEvents``; a box
  may read its own run) after the last event it knows was stored, drops from the queue the leading
  events it finds there, and sends only the rest. A request that certainly never arrived (no
  connection was made) is sent again as it is. Nothing behind a batch overtakes it.
* **Back-off while the API is unreachable.** A transport failure, a 5xx or a 429 waits and retries,
  the wait doubling from 0.5 s to at most 60 s. It keeps retrying for as long as the box lives:
  the run's time limit and ``flush``'s deadline bound it, and dropping an event would be worse.
* **Stop at once.** ``run_operation.stale_fencing`` or ``auth.unauthenticated`` empties the queue,
  sends nothing more, and calls ``on_stop`` so the entry point can cancel the work in progress
  (repo rule 10). Any later ``emit`` raises the same stop.
* **A run that ended takes no more events.** ``run.ended``, or a batch M9 stored only in part (it
  ended the run partway through), drops the rest: those events belong to no run.

What is checked here before queueing, so one bad event cannot block every event behind it: the type
is box-reportable (M09 section 4) and the payload is at most 64 KiB of compact UTF-8 JSON.
"""

import asyncio
import json
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from oaf_kernel.contracts.m09_orchestrator import BOX_REPORTABLE_TYPES, MAX_EVENT_PAYLOAD_BYTES

from oaf_box.agent.errors import BoxStop, Refused, Unreachable

if TYPE_CHECKING:
    from oaf_box.agent.client import BoxClient

__all__ = ["FIRST_BACKOFF_S", "MAX_BACKOFF_S", "MAX_BATCH", "EventSender"]

MAX_BATCH = 50
FIRST_BACKOFF_S = 0.5
MAX_BACKOFF_S = 60.0

Sleep = Callable[[float], Awaitable[None]]


def _same_event(stored: dict[str, Any], sent: dict[str, Any]) -> bool:
    """Whether ``stored`` (as ``listRunEvents`` returns it) is ``sent`` (as the box queued it).

    M9 adds ``run_id`` to every payload and drops the fields marked *data* in a summary-only run,
    so the stored payload is the sent one, plus ``run_id``, less some keys."""
    if stored.get("type") != sent["type"]:
        return False
    payload = stored.get("payload")
    if not isinstance(payload, dict):
        return False
    extra = set(payload) - set(sent["payload"]) - {"run_id"}
    return not extra and all(
        payload[key] == value for key, value in sent["payload"].items() if key in payload
    )


def payload_bytes(payload: dict[str, Any]) -> int:
    """The size M9 counts: compact JSON, UTF-8, non-ASCII as itself."""
    return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


class EventSender:
    """One run's event queue and the task that drains it."""

    def __init__(
        self,
        client: "BoxClient",
        *,
        sleep: Sleep = asyncio.sleep,
        max_batch: int = MAX_BATCH,
        first_backoff_s: float = FIRST_BACKOFF_S,
        max_backoff_s: float = MAX_BACKOFF_S,
    ) -> None:
        if not 1 <= max_batch <= MAX_BATCH:
            raise ValueError(f"max_batch must be within 1..{MAX_BATCH}")
        self._client = client
        self.sleep: Sleep = sleep
        self._max_batch = max_batch
        self._first_backoff_s = first_backoff_s
        self._max_backoff_s = max_backoff_s
        self._queue: deque[dict[str, Any]] = deque()
        self._task: asyncio.Task[None] | None = None
        self._idle = asyncio.Event()
        self._idle.set()
        #: The refusal that stopped the sender, if one did.
        self.failure: BaseException | None = None
        #: Called once with the stop when ``stale_fencing`` or ``unauthenticated`` comes back.
        self.on_stop: Callable[[BoxStop], None] | None = None
        #: True once M9 said the run ended; later events are dropped.
        self.ended = False
        #: How many events M9 confirmed stored.
        self.sent = 0
        #: The id of the last event of this run known to be stored when a batch goes out; the
        #: read-back after a lost answer looks only after it. ``_baseline`` says it was read.
        self._last_id: str | None = None
        self._baseline = False
        #: A batch went out and its answer was lost: read back before sending anything. The
        #: read-back may acknowledge only that batch (its length), never events queued after it.
        self._uncertain = False
        self._lost_batch = 0
        #: How many times a read-back found events already stored (for the box's own tests).
        self.reconciled = 0

    def __repr__(self) -> str:
        return f"EventSender(queued={len(self._queue)}, sent={self.sent})"

    @property
    def queued(self) -> int:
        return len(self._queue)

    def emit(self, type_: str, payload: dict[str, Any]) -> None:
        """Queue one event. Raises the stop if the box was told to stop; ``ValueError`` for an
        event M9 would refuse."""
        if isinstance(self.failure, BoxStop):
            raise self.failure
        if type_ not in BOX_REPORTABLE_TYPES:
            raise ValueError(f"{type_!r} is not a box-reportable event type")
        if payload_bytes(payload) > MAX_EVENT_PAYLOAD_BYTES:
            raise ValueError("event payload is larger than 64 KiB")
        if self.ended or self.failure is not None:
            return
        self._queue.append({"type": type_, "payload": payload, "schema_version": 1})
        self._idle.clear()
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._drain())

    async def flush(self, timeout: float | None = None) -> None:
        """Wait until every queued event was stored (or dropped because the run ended).

        Raises the failure that stopped the sender, and ``TimeoutError`` past ``timeout``."""
        if self._queue and (self._task is None or self._task.done()) and self.failure is None:
            self._task = asyncio.get_running_loop().create_task(self._drain())
        await asyncio.wait_for(self._idle.wait(), timeout)
        if self.failure is not None:
            raise self.failure

    async def aclose(self) -> None:
        """Stop the drain task without waiting for the queue."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._idle.set()

    async def _read_baseline(self) -> None:
        """Where this box's events start: the last event of the run before its first send."""
        events = await self._client.read_own_events()
        self._last_id = str(events[-1]["id"]) if events else None
        self._baseline = True

    async def _read_back(self) -> None:
        """After a lost answer: drop from the queue's head what M9 already stored."""
        events = await self._client.read_own_events()
        start = 0
        if self._last_id is not None:
            for index, event in enumerate(events):
                if str(event.get("id")) == self._last_id:
                    start = index + 1
        mine = [e for e in events[start:] if e.get("type") in BOX_REPORTABLE_TYPES]
        found = 0
        limit = min(self._lost_batch, len(self._queue))
        while found < len(mine) and found < limit and _same_event(mine[found], self._queue[found]):
            found += 1
        if found:
            self.reconciled += found
            self.sent += found
            self._last_id = str(mine[found - 1]["id"])
            for _ in range(found):
                self._queue.popleft()
        self._uncertain = False
        self._lost_batch = 0

    def _give_up(self, failure: BaseException) -> None:
        self.failure = failure
        self._queue.clear()
        if isinstance(failure, BoxStop) and self.on_stop is not None:
            self.on_stop(failure)

    async def _drain(self) -> None:
        backoff = self._first_backoff_s
        try:
            while self._queue:
                try:
                    if not self._baseline:
                        await self._read_baseline()
                    if self._uncertain:
                        await self._read_back()
                        if not self._queue:
                            break
                    batch = [self._queue[i] for i in range(min(self._max_batch, len(self._queue)))]
                    try:
                        ids = await self._client.append_events(batch)
                    except Unreachable as lost:
                        if lost.maybe_delivered:
                            self._uncertain = True
                            self._lost_batch = len(batch)
                        raise
                except Unreachable:
                    await self.sleep(backoff)
                    backoff = min(backoff * 2, self._max_backoff_s)
                    continue
                except BoxStop as stop:
                    self._give_up(stop)
                    return
                except Refused as refused:
                    if refused.code == "run.ended":
                        self.ended = True
                        self._queue.clear()
                        return
                    self._give_up(refused)
                    return
                backoff = self._first_backoff_s
                stored = len(ids)
                self.sent += stored
                if ids:
                    self._last_id = ids[-1]
                if stored < len(batch):
                    # M9 decided the run ended partway through the batch (M09 section 4).
                    self.ended = True
                    self._queue.clear()
                    return
                for _ in batch:
                    self._queue.popleft()
        except asyncio.CancelledError:
            raise
        except Exception as unexpected:  # noqa: BLE001 - the sender must never die silently
            self._give_up(unexpected)
        finally:
            if not self._queue or self.failure is not None:
                self._idle.set()
