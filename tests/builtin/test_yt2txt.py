# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""YouTube transcripts: one job per video, long texts in parts, and each failure's reason."""

import json
from typing import Any

import pytest

from oaf_box.builtin import yt2txt
from oaf_box.builtin._route import Failure
from tests.builtin.broker import Answer
from tests.builtin.conftest import Box
from tests.builtin.upstream import YT2TXT, YT_JOB, YT_URL, yt_job

_JOB = f"/v1/jobs/{YT_JOB}"


async def test_a_new_video_is_started_once_and_read(box: Box) -> None:
    result = await box.call(
        "yt2txt.transcribe", {"url": "https://youtu.be/dQw4w9WgXcQ?t=9", "language": "en"}
    )
    assert result.output == {
        "job_id": YT_JOB,
        "status": "completed",
        "title": "A video",
        "channel": "",
        "duration_seconds": 212.0,
        "language": "en",
        "text": "We are no strangers.",
        "truncated": False,
        "next_offset": 0,
    }
    (started,) = [s for s in box.broker.seen if s.method == "POST"]
    assert json.loads(started.body) == {"url": YT_URL, "async": True, "language": "en"}


@pytest.mark.parametrize("status", ["completed", "processing"])
async def test_a_video_the_account_already_has_is_never_started_again(
    box: Box, status: str
) -> None:
    box.broker.routes[YT2TXT] = [
        Answer("GET", "/v1/jobs", body={"jobs": [{"job_id": "x"}, yt_job(status)]}),
        Answer("GET", _JOB, body=yt_job()),
    ]
    result = await box.call("yt2txt.transcribe", {"url": YT_URL})
    assert result.output is not None and result.output["status"] == "completed"
    assert [s.method for s in box.broker.seen] == ["GET", "GET"]


async def test_an_odd_length_is_left_out(box: Box) -> None:
    box.broker.routes[YT2TXT] = [Answer("GET", _JOB, body=yt_job(duration_seconds="3:20"))]
    result = await box.call("yt2txt.get_transcript", {"job_id": YT_JOB})
    assert result.output is not None and result.output["duration_seconds"] == 0


async def test_a_failed_job_does_not_stop_a_new_try(box: Box) -> None:
    box.broker.routes[YT2TXT][0] = Answer("GET", "/v1/jobs", body={"jobs": [yt_job("failed")]})
    result = await box.call("yt2txt.transcribe", {"url": YT_URL})
    assert result.output is not None
    assert [s.method for s in box.broker.seen] == ["GET", "POST", "GET"]


async def test_a_long_transcript_comes_in_parts(box: Box) -> None:
    words = "a" * yt2txt.MAX_TEXT_CHARS + "tail"
    box.broker.routes[YT2TXT] = [
        Answer("GET", _JOB, body=yt_job(transcription={"text": words, "language": "en"}))
    ]
    first = (await box.call("yt2txt.get_transcript", {"job_id": YT_JOB})).output
    assert first is not None and first["truncated"] is True
    rest = {"job_id": YT_JOB, "offset": first["next_offset"]}
    last = (await box.call("yt2txt.get_transcript", rest)).output
    assert last is not None and first["text"] + last["text"] == words
    assert (last["truncated"], last["next_offset"]) == (False, 0)


def test_a_job_still_running_is_waited_for_and_then_answered_processing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    asked: list[str] = []

    def call(method: str, path: str, until: float, payload: Any = None) -> Any:
        asked.append(path)
        return yt_job("processing")

    monkeypatch.setattr(yt2txt, "_call", call)
    monkeypatch.setattr(yt2txt.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(yt2txt.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    answer = yt2txt.get_transcript({"job_id": YT_JOB})
    assert (answer["status"], answer["job_id"], answer["text"]) == ("processing", YT_JOB, "")
    assert clock[0] == 100.0 + yt2txt.WAIT_S and len(asked) == 10


@pytest.mark.parametrize(
    ("job", "code", "says"),
    [
        ({"error_code": "VIDEO_UNAVAILABLE"}, "tool.input_invalid", "private"),
        ({"error_code": "QUOTA_EXCEEDED"}, "connection.needs_attention", "minutes"),
        ({"error_code": "SOMETHING_NEW"}, "platform.unavailable", "could not transcribe"),
        ({"status": "cancelled"}, "tool.input_invalid", "cancelled"),
    ],
)
async def test_a_job_that_did_not_finish_says_why(
    box: Box, job: dict[str, Any], code: str, says: str
) -> None:
    failed = (
        yt_job("failed", error_message="planted upstream text", **job)
        if ("status" not in job)
        else yt_job("cancelled")
    )
    box.broker.routes[YT2TXT] = [Answer("GET", _JOB, body=failed)]
    result = await box.call("yt2txt.get_transcript", {"job_id": YT_JOB})
    assert result.error is not None and result.error.code == code
    assert says in result.error.message and "planted" not in result.error.message


@pytest.mark.parametrize(
    ("status", "detail", "code"),
    [
        (429, {"error": {"code": "VIDEO_OVER_DAILY_LIMIT"}}, "tool.input_invalid"),
        (402, {"error": {"code": "QUOTA_EXCEEDED"}}, "connection.needs_attention"),
        (401, {"error": {"code": "INVALID_TOKEN"}}, "connection.needs_attention"),
        (422, [{"loc": ["body"]}], "tool.input_invalid"),
        (502, "planted upstream text", "platform.unavailable"),
    ],
)
async def test_a_refused_request_says_why(box: Box, status: int, detail: Any, code: str) -> None:
    box.broker.routes[YT2TXT][1] = Answer(
        "POST", "/v1/transcribe", status=status, body={"detail": detail}
    )
    result = await box.call("yt2txt.transcribe", {"url": YT_URL})
    assert result.error is not None and result.error.code == code
    assert "planted" not in result.error.message


@pytest.mark.parametrize(
    "url",
    [
        "https://vimeo.com/1",
        "https://www.youtube.com/playlist?list=PL1",
        "https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/",
        "https://[bad",
        "dQw4w9WgXcQ",
    ],
)
async def test_only_one_youtube_video_is_taken(box: Box, url: str) -> None:
    result = await box.call("yt2txt.transcribe", {"url": url})
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert not box.broker.seen


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?list=PL1&v=dQw4w9WgXcQ",
        "https://m.youtube.com/shorts/dQw4w9WgXcQ?feature=share",
        "https://www.youtube.com/live/dQw4w9WgXcQ/",
        " https://youtu.be/dQw4w9WgXcQ ",
    ],
)
def test_every_spelling_of_a_link_names_the_same_video(url: str) -> None:
    assert yt2txt.video_id(url) == "dQw4w9WgXcQ"


def test_a_link_without_a_video_is_refused() -> None:
    with pytest.raises(Failure):
        yt2txt.video_id("https://www.youtube.com/watch?v=short")
