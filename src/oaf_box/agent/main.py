# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``run_box``: the box agent's lifetime, from the run's files to the exit status.

1. Wait (bounded) for ``oaf-runner`` to write ``/run/oaf/run_token`` and ``/run/oaf/fencing``: it
   writes them after the container starts, because a tmpfs exists only once it is mounted
   (``oaf-runner`` ``DockerBackend.create_box``). Then ``BoxTokens.load()``; a file still missing or
   unreadable is exit 78 with ``oaf-box: run token unavailable``.
2. Run ``entry(client)``. The work emits events through ``client.events``.
3. Flush the events and exit with the status ``errors`` lists.

**SIGTERM** (M10 ``stop_box``) cancels the work, flushes what is queued within 5 s and exits 0.
**A stop answer** (``stale_fencing``: 75; ``unauthenticated``: 77) cancels the work at once,
wherever it came from, and nothing more is sent. While the run waits for a person or a child
(``client.waiting``), a refused token is the wait itself: M9 drops the claim of a run that waits
without a box (M09 *Waiting*), so the box stops with 0.

Nothing printed here holds a secret: every line is built from a code, a setting name or a type.
"""

import asyncio
import signal
import sys
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any

import httpx

from oaf_box.agent.client import BoxClient, new_http_client
from oaf_box.agent.errors import (
    EXIT_CONFIG,
    EXIT_OK,
    EXIT_SOFTWARE,
    BoxStop,
    Refused,
    TokenExpired,
    Unreachable,
)
from oaf_box.agent.events import Sleep
from oaf_box.agent.tokens import RUN_DIR, BoxTokens, TokenUnavailable

__all__ = [
    "BOX_FAILED",
    "FLUSH_AT_END_S",
    "FLUSH_ON_TERM_S",
    "READY_DEADLINE_S",
    "Entry",
    "failure_reason",
    "run_box",
]

#: SIGTERM: the queued events get this long, then the box exits 0 (P2-1b).
FLUSH_ON_TERM_S = 5.0
#: The work ended: the queue gets this long to drain across an outage before the box gives up.
FLUSH_AT_END_S = 600.0
#: How long the box waits for the runner to write its files.
READY_DEADLINE_S = 30.0
_READY_POLL_S = 0.1

Entry = Callable[[BoxClient], Coroutine[Any, Any, None]]


def _say(line: str) -> None:
    print(line if line.startswith("oaf-box:") else f"oaf-box: {line}", file=sys.stderr)


async def _wait_for_files(run_dir: Path, deadline_s: float) -> None:
    loop = asyncio.get_running_loop()
    until = loop.time() + deadline_s
    while not ((run_dir / "run_token").exists() and (run_dir / "fencing").exists()):
        if loop.time() >= until:
            return
        await asyncio.sleep(_READY_POLL_S)


def _cancelled_from_outside() -> bool:
    """Whether the task running ``run_box`` is itself being cancelled, as opposed to the work it
    cancelled. Swallowing an outside cancellation would turn a caller's timeout into an answer."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def _flush_before_failing(client: BoxClient) -> int:
    """The work failed: what it reported before failing is still delivered, within the SIGTERM
    budget, so the run's events say how far it got. A stop answer met while flushing keeps its
    own status (75, 77); otherwise the failure is 70."""
    try:
        await client.events.flush(FLUSH_ON_TERM_S)
    except BoxStop as stop:
        return _stop_status(stop, client)
    except Exception:  # noqa: BLE001 - the box is already failing; nothing more to say
        pass
    return EXIT_SOFTWARE


#: The code a failure with no platform code of its own is reported under.
BOX_FAILED = "box.failed"


def failure_reason(failure: BaseException) -> tuple[str, str]:
    """``(code, message)`` for the work's failure, as the run's log says it. Built from a code, a
    status, a method and path and a type name only: never a response body, a query or a secret."""
    if isinstance(failure, Refused):
        where = f" to {failure.where}" if failure.where else ""
        return failure.code, f"the platform refused a call{where} (HTTP {failure.status})"
    if isinstance(failure, Unreachable):
        where = f" to {failure.where}" if failure.where else ""
        if failure.code is not None:
            status = f"HTTP {failure.status}"
            return failure.code, f"the platform could not serve a call{where} ({status})"
        answer = f"HTTP {failure.status}" if failure.status else "no answer"
        # Not ``reason``: free text, so it stays on stderr and off the customer-visible run.
        return BOX_FAILED, f"no usable answer to a call{where} ({answer})"
    return BOX_FAILED, f"the box ended unexpectedly: {type(failure).__name__}"


def _report_reason(client: BoxClient, failure: BaseException) -> None:
    """Queue one ``run.log.appended`` line saying why the box is about to exit 70, so the person
    and the assistant read the reason on the run instead of a bare ``exit_70`` (#635). It goes out
    with the flush that follows; if the events themselves cannot be sent, the stderr line above is
    all that is left, and that is said there."""
    code, message = failure_reason(failure)
    try:
        client.events.emit(
            "run.log.appended", {"line": f"oaf-box: stopping with exit 70: {code}: {message}"}
        )
    except Exception:  # noqa: BLE001 - the box is already failing; the stderr line stands
        pass


def _stop_status(stop: BoxStop, client: BoxClient) -> int:
    if isinstance(stop, TokenExpired) and client.waiting:
        _say("the run is waiting; this box is no longer needed")
        return EXIT_OK
    _say(stop.message)
    return stop.exit_code


async def run_box(
    entry: Entry,
    *,
    run_dir: Path = RUN_DIR,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep | None = None,
    ready_deadline_s: float = READY_DEADLINE_S,
    handle_sigterm: bool = True,
) -> int:
    """Run ``entry`` as this box's work and return the box's exit status."""
    await _wait_for_files(run_dir, ready_deadline_s)
    try:
        tokens = BoxTokens.load(run_dir, env)
    except TokenUnavailable as unavailable:
        _say(str(unavailable))
        return EXIT_CONFIG

    http = new_http_client(transport)
    client = BoxClient(tokens, http)
    if sleep is not None:
        client.events.sleep = sleep
    loop = asyncio.get_running_loop()
    work: asyncio.Task[None] = loop.create_task(entry(client))
    terminated = False
    final: asyncio.Task[None] | None = None

    def on_sigterm() -> None:
        nonlocal terminated
        terminated = True
        work.cancel()
        if final is not None:
            final.cancel()

    def on_stop(_: BoxStop) -> None:
        work.cancel()

    client.events.on_stop = on_stop
    installed = False
    if handle_sigterm:
        try:
            loop.add_signal_handler(signal.SIGTERM, on_sigterm)
            installed = True
        except (NotImplementedError, RuntimeError):
            installed = False
    try:
        try:
            await work
        except asyncio.CancelledError:
            if _cancelled_from_outside():
                raise
            if client.stopped is not None:
                return _stop_status(client.stopped, client)
            if isinstance(client.events.failure, BoxStop):
                return _stop_status(client.events.failure, client)
            if not terminated:
                raise
            try:
                await client.events.flush(FLUSH_ON_TERM_S)
            except (TimeoutError, BoxStop, Refused):
                pass
            return EXIT_OK
        except BoxStop as stop:
            return _stop_status(client.stopped or stop, client)
        final = loop.create_task(client.events.flush(FLUSH_AT_END_S))
        try:
            await final
        except asyncio.CancelledError:
            if not terminated or _cancelled_from_outside():
                raise
            try:
                await client.events.flush(FLUSH_ON_TERM_S)
            except (TimeoutError, BoxStop, Refused):
                pass
            return EXIT_OK
        except BoxStop as stop:
            return _stop_status(stop, client)
        except TimeoutError:
            _say("the run's events could not be delivered")
            return EXIT_SOFTWARE
        except Refused as refused:
            _say(f"the run's events were refused: {refused.code}")
            return EXIT_SOFTWARE
        return EXIT_OK
    except Refused as refused:
        _say(f"the run could not be reported: {refused.code}")
        _report_reason(client, refused)
        return await _flush_before_failing(client)
    except Exception as unexpected:  # noqa: BLE001 - the box's last line; nothing above caught it
        _say(f"the box ended unexpectedly: {type(unexpected).__name__}")
        _report_reason(client, unexpected)
        return await _flush_before_failing(client)
    finally:
        if installed:
            loop.remove_signal_handler(signal.SIGTERM)
        await client.events.aclose()
        await http.aclose()
