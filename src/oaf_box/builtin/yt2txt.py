# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""YouTube transcripts through yt2txt.com (connection kind ``yt2txt``; route template ``yt2txt``).

``yt2txt.transcribe`` gives the words of one video. The service works in the background, so the
tool starts the job, waits up to ``WAIT_S`` and answers the transcript, or ``processing`` with the
job's id for ``yt2txt.get_transcript`` to ask again. A transcript costs the connection's minutes,
so a video among the account's newest ``RECENT_JOBS`` that is done or running is read again and not
started twice: that also makes a repeated call safe.
"""

import json
import re
import time
import urllib.parse
from typing import Any

from ._route import Failure, Response, connection_route, send, service_failure

TEMPLATE = "yt2txt"
#: How long one call waits for a transcript, and between two looks at the job.
WAIT_S = 45.0
POLL_S = 5.0
MAX_TEXT_CHARS = 100_000
#: The newest jobs looked through for the same video.
RECENT_JOBS = 100
_RUNNING = ("pending", "processing")
_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com")
_VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")

_INPUT = "tool.input_invalid"
_LIMIT = "broker.rate_limited"
_LATER = "platform.unavailable"
#: The service's own codes, for a refused request or a failed job, in our words.
_REASONS = {
    "QUOTA_EXCEEDED": ("connection.needs_attention", "the yt2txt account has no minutes left"),
    "DAILY_LIMIT_EXCEEDED": (_LIMIT, "the yt2txt account used today's minutes"),
    "VIDEO_OVER_DAILY_LIMIT": (_INPUT, "the video is longer than the yt2txt plan allows in a day"),
    "RATE_LIMITED": (_LIMIT, "yt2txt had too many requests this hour"),
    "VIDEO_TOO_LONG": (_INPUT, "the video is too long for yt2txt"),
    "UNSUPPORTED_LANGUAGE": (_INPUT, "yt2txt does not support the video's language"),
    "LIVE_STREAM": (_INPUT, "a live stream cannot be transcribed while it is running"),
    "VIDEO_UNAVAILABLE": (_INPUT, "the video is private, removed or not available"),
    "INVALID_VIDEO": (_INPUT, "yt2txt could not read the video"),
    "JOB_NOT_FOUND": (_INPUT, "the yt2txt account has no job with this id"),
    "CANCELLED": (_INPUT, "the job was cancelled"),
    "TIMEOUT": (_LATER, "the transcription took too long; trying again often works"),
    "BOT_DETECTION": (_LATER, "YouTube refused the download; trying again later often works"),
}


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _reason(code: object) -> Failure | None:
    known = _REASONS.get(code) if isinstance(code, str) else None
    return Failure(*known) if known else None


def _call(method: str, path: str, until: float, payload: dict[str, Any] | None = None) -> Any:
    headers, body = {}, None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    answer = send(
        connection_route(TEMPLATE), method, path, headers=headers, body=body, deadline=until
    )
    if answer.status not in (200, 202):
        raise _refused(answer)
    data = answer.json()
    if not isinstance(data, dict):
        raise Failure("tool.output_invalid", "yt2txt did not answer an object")
    return data


def _refused(answer: Response) -> Failure:
    if answer.broker_code() is None:
        try:
            detail = _object(_object(answer.json()).get("detail"))
        except Failure:
            detail = {}
        if (known := _reason(_object(detail.get("error")).get("code"))) is not None:
            return known
    return service_failure(answer, "yt2txt did not answer as expected")


def video_id(url: str) -> str:
    """The video's id in a YouTube link, or ``tool.input_invalid``."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        host = ""
    found = ""
    if host == "youtu.be":
        found = parts.path.strip("/")
    elif host in _HOSTS:
        kind, _, rest = parts.path.strip("/").partition("/")
        if kind == "watch":
            found = urllib.parse.parse_qs(parts.query).get("v", [""])[0]
        elif kind in ("shorts", "live", "embed"):
            found = rest
    if _VIDEO.fullmatch(found) is None:
        raise Failure(_INPUT, "the URL is not a link to one YouTube video")
    return found


def _known_job(video: str, until: float) -> str:
    """The newest job of this account for the video that is done or running, or an empty text."""
    for job in _call("GET", f"/v1/jobs?limit={RECENT_JOBS}", until).get("jobs") or []:
        if not isinstance(job, dict) or job.get("status") not in (*_RUNNING, "completed"):
            continue
        try:
            same = video_id(str(job.get("youtube_url", ""))) == video
        except Failure:
            continue
        if same and isinstance(job.get("job_id"), str):
            return str(job["job_id"])
    return ""


def _read(job_id: str, offset: int, started: float) -> dict[str, Any]:
    """The job's transcript from ``offset``, waiting for it until ``WAIT_S`` after ``started``."""
    path = f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}"
    until = started + WAIT_S
    while True:
        job = _call("GET", path, max(until, time.monotonic()) + 10.0)
        status = job.get("status")
        if status not in _RUNNING or time.monotonic() + POLL_S > until:
            break
        time.sleep(POLL_S)
    if status in _RUNNING:
        return _answer(job_id, "processing", job, "", 0)
    if status != "completed":
        code = "CANCELLED" if status == "cancelled" else job.get("error_code")
        raise _reason(code) or Failure(_LATER, "yt2txt could not transcribe the video")
    words = _object(job.get("transcription")).get("text")
    return _answer(job_id, "completed", job, words if isinstance(words, str) else "", offset)


def _answer(
    job_id: str, status: str, job: dict[str, Any], words: str, offset: int
) -> dict[str, Any]:
    video = _object(job.get("video"))
    length = job.get("duration_seconds")
    end = offset + MAX_TEXT_CHARS
    more = len(words) > end
    return {
        "job_id": job_id,
        "status": status,
        "title": str(video.get("title") or ""),
        "channel": str(video.get("channel") or ""),
        "duration_seconds": length if isinstance(length, (int, float)) else 0,
        "language": str(_object(job.get("transcription")).get("language") or ""),
        "text": words[offset:end],
        "truncated": more,
        "next_offset": end if more else 0,
    }


def transcribe(given: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    video = video_id(str(given["url"]))
    job_id = _known_job(video, started + WAIT_S)
    if not job_id:
        asked = {"url": f"https://www.youtube.com/watch?v={video}", "async": True}
        if given.get("language"):
            asked["language"] = str(given["language"])
        job_id = str(_call("POST", "/v1/transcribe", started + WAIT_S, asked).get("job_id") or "")
        if not job_id:
            raise Failure("tool.output_invalid", "yt2txt did not answer a job id")
    return _read(job_id, 0, started)


def get_transcript(given: dict[str, Any]) -> dict[str, Any]:
    return _read(str(given["job_id"]), int(given.get("offset", 0)), time.monotonic())
