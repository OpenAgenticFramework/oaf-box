# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Recorded upstream answers, in each service's documented response shape, behind the fake broker.

The route names are what the runner would bind: ``<connection_id>.<template>`` for a connection,
``free.<host>`` for one of the agent's allowed hosts. Every example input under ``examples/`` is
answered here; family tests add the answers their own cases need.
"""

import base64
from typing import Any

from oaf_box.builtin import calendar, email, github, gmail
from oaf_box.builtin._route import key_digest
from tests.builtin.broker import Answer

#: The idempotency key every keyed example call carries.
KEY = "run_0123456789abcdef0123456789abcdef.call_7"

GMAIL = "conn_gmail.gmail_api"
CALENDAR = "conn_cal.calendar_api"
GITHUB = "conn_gh.github_api"
HTTP = "conn_http.http"
SERPAPI = "conn_serp.serpapi"
YT2TXT = "conn_yt.yt2txt"
#: The email connection and its two broker mail routes (OpenAgenticFramework#668).
MAIL_CONNECTION = "con_" + "ab" * 16
MAIL_READ = f"{MAIL_CONNECTION}.mail_read"
MAIL_SEND = f"{MAIL_CONNECTION}.mail_send"
SITE = "free.example.com"
FEEDS = "free.feeds.example.org"

#: The routes each tool is bound to, as the runner's ``tool_routes``. ``web.fetch`` and
#: ``rss.read`` are also bound the HTTP connection's route, which the library must not give them.
TOOL_ROUTES: dict[str, list[str]] = {
    **{t: [GMAIL] for t in ("gmail.search", "gmail.read", "gmail.send", "gmail.find_sent")},
    **{
        t: [CALENDAR]
        for t in ("calendar.list_events", "calendar.create_event", "calendar.get_event")
    },
    **{
        t: [GITHUB]
        for t in (
            "github.get_issue",
            "github.list_issues",
            "github.create_issue",
            "github.comment",
            "github.find_by_marker",
        )
    },
    **{t: [MAIL_READ, MAIL_SEND] for t in ("email.read", "email.send", "email.find_sent")},
    "serpapi.search": [SERPAPI],
    **{t: [YT2TXT] for t in ("yt2txt.transcribe", "yt2txt.get_transcript")},
    "http.get": [SITE, HTTP],
    "http.request": [SITE, HTTP],
    "web.fetch": [SITE, FEEDS, HTTP],
    "rss.read": [SITE, FEEDS, HTTP],
}


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


SENT_ID = "18f0b2c3d4e5f6a7"
_MSGS = "/gmail/v1/users/me/messages"
GMAIL_ANSWERS = [
    Answer(
        "GET",
        _MSGS,
        query={"q": "from:alice@example.com newer_than:7d", "maxResults": "10"},
        body={"messages": [{"id": "18f0a1", "threadId": "18f0a0"}], "resultSizeEstimate": 1},
    ),
    Answer(
        "GET",
        f"{_MSGS}/18f0a1",
        query={"format": "full"},
        body={
            "id": "18f0a1",
            "threadId": "18f0a0",
            "snippet": "Hello from Alice",
            "payload": {
                "mimeType": "multipart/alternative",
                "headers": [
                    {"name": "From", "value": "Alice <alice@example.com>"},
                    {"name": "To", "value": "bob@example.com"},
                    {"name": "Subject", "value": "Hello"},
                    {"name": "Date", "value": "Tue, 17 Nov 2026 09:00:00 +0000"},
                ],
                "parts": [
                    {"mimeType": "text/html", "body": {"data": _b64("<p>Hello from Alice</p>")}},
                    {"mimeType": "text/plain", "body": {"data": _b64("Hello from Alice\n")}},
                ],
            },
        },
    ),
    Answer(
        "POST",
        f"{_MSGS}/send",
        body={"id": SENT_ID, "threadId": SENT_ID, "labelIds": ["SENT"]},
    ),
    Answer(
        "GET",
        _MSGS,
        query={"q": f"in:sent rfc822msgid:{gmail.message_id(KEY)[1:-1]}", "maxResults": "5"},
        body={"messages": [{"id": SENT_ID, "threadId": SENT_ID}], "resultSizeEstimate": 1},
    ),
    Answer(
        "GET",
        f"{_MSGS}/{SENT_ID}",
        query={"format": "metadata", "metadataHeaders": gmail.IDEMPOTENCY_HEADER},
        body={
            "id": SENT_ID,
            "threadId": SENT_ID,
            "payload": {"headers": [{"name": gmail.IDEMPOTENCY_HEADER, "value": key_digest(KEY)}]},
        },
    ),
]


def event(ident: str, summary: str = "Planning") -> dict[str, Any]:
    return {
        "kind": "calendar#event",
        "id": ident,
        "status": "confirmed",
        "htmlLink": f"https://www.google.com/calendar/event?eid={ident}",
        "summary": summary,
        "start": {"dateTime": "2026-11-20T15:00:00Z"},
        "end": {"dateTime": "2026-11-20T15:30:00Z"},
    }


EVENT_ID = calendar.event_id(KEY)
_EVENTS = "/calendar/v3/calendars/primary/events"
CALENDAR_ANSWERS = [
    Answer(
        "GET",
        _EVENTS,
        query={
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": "10",
            "timeMin": "2026-11-18T00:00:00Z",
        },
        body={"kind": "calendar#events", "items": [event("abc123def", "Standup")]},
    ),
    Answer("POST", _EVENTS, body=event(EVENT_ID)),
    Answer("GET", f"{_EVENTS}/{EVENT_ID}", body=event(EVENT_ID)),
]


def issue(number: int, title: str, body: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": "open",
        "body": body,
        "user": {"login": "octocat"},
        "labels": [{"name": "bug"}],
        "comments": 2,
        "html_url": f"https://github.com/acme/widgets/issues/{number}",
        **extra,
    }


_REPO = "/repos/acme/widgets"
GITHUB_ANSWERS = [
    Answer("GET", f"{_REPO}/issues/42", body=issue(42, "Widgets wobble", "They wobble.")),
    Answer(
        "GET",
        f"{_REPO}/issues",
        query={"state": "open", "per_page": "30", "page": "1"},
        body=[issue(42, "Widgets wobble"), issue(40, "Docs", pull_request={"url": "x"})],
    ),
    Answer(
        "POST",
        f"{_REPO}/issues",
        status=201,
        body=issue(43, "Nightly build failed", f"x\n\n{github.marker(KEY)}"),
    ),
    Answer(
        "POST",
        f"{_REPO}/issues/42/comments",
        status=201,
        body={"id": 9001, "html_url": "https://github.com/acme/widgets/issues/42#c9001"},
    ),
    Answer(
        "GET",
        f"{_REPO}/issues",
        query={
            "state": "all",
            "sort": "created",
            "direction": "desc",
            "per_page": "100",
            "page": "1",
        },
        body=[
            issue(43, "Nightly build failed", f"The nightly build failed.\n\n{github.marker(KEY)}"),
            issue(41, "Older", "nothing here"),
        ],
    ),
]

PAGE = """<!doctype html><html><head><title>Example Domain</title>
<style>body { color: red }</style><script>var planted = "script text";</script></head>
<body><h1>Example Domain</h1><p>This domain is for use in examples.</p></body></html>"""

#: A search's answer, cut to the fields that matter and a few of the many that do not.
SERPAPI_ANSWERS = [
    Answer(
        "GET",
        "/search.json",
        query={"engine": "google", "q": "dog food delivery chile", "gl": "cl", "hl": "es"},
        body={
            "search_metadata": {"status": "Success", "json_endpoint": "https://serpapi.com/x.json"},
            "organic_results": [
                {
                    "position": 1,
                    "title": "RedPet Chile",
                    "link": "https://redpet.example/",
                    "redirect_link": "https://www.google.com/url?q=https://redpet.example/",
                    "displayed_link": "https://redpet.example",
                    "snippet": "Alimento para perros con despacho.",
                    "snippet_highlighted_words": ["perros"],
                    "source": "RedPet",
                },
                {"position": 2, "title": "No link"},
            ],
            "related_searches": [{"query": "Pet delivery Chile", "link": "https://g.example"}],
        },
    )
]
YT_JOB = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
YT_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def yt_job(status: str = "completed", **more: Any) -> dict[str, Any]:
    done = status == "completed"
    words = {"text": "We are no strangers.", "raw_text": "we are", "language": "en"}
    return {
        "job_id": YT_JOB,
        "youtube_url": YT_URL,
        "status": status,
        "duration_seconds": 212.0 if done else None,
        "video": {"id": "dQw4w9WgXcQ", "title": "A video", "channel": None} if done else None,
        "transcription": words if done else None,
        "error_code": None,
        **more,
    }


YT2TXT_ANSWERS = [
    Answer("GET", "/v1/jobs", query={"limit": "100"}, body={"jobs": [], "total": 0}),
    Answer("POST", "/v1/transcribe", status=202, body={"job_id": YT_JOB, "status": "processing"}),
    Answer("GET", f"/v1/jobs/{YT_JOB}", body=yt_job()),
]
HTTP_ANSWERS = {
    SITE: [
        Answer("GET", "/status", body={"ok": True}, headers={"ETag": '"v1"'}),
        Answer("GET", "/", body=PAGE, headers={"Content-Type": "text/html; charset=utf-8"}),
        Answer("POST", "/hooks/build", status=202, body="queued"),
    ],
    HTTP: [Answer("GET", "/v1/items", body={"items": [1, 2, 3]})],
}

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Example News</title>
<item><title>First</title><link>https://feeds.example.org/1</link>
<pubDate>Tue, 17 Nov 2026 09:00:00 GMT</pubDate><description>The first item.</description></item>
<item><title>Second</title><link>https://feeds.example.org/2</link>
<pubDate>Mon, 16 Nov 2026 09:00:00 GMT</pubDate><description>The second item.</description></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Example Atom</title>
<entry><title>Entry one</title><link href="https://feeds.example.org/a/1"/>
<updated>2026-11-17T09:00:00Z</updated><summary>One.</summary></entry></feed>"""

FEED_ANSWERS = [
    Answer("GET", "/news.xml", body=RSS, headers={"Content-Type": "application/rss+xml"}),
    Answer("GET", "/atom.xml", body=ATOM, headers={"Content-Type": "application/atom+xml"}),
]


def all_answers() -> dict[str, list[Answer]]:
    return {
        GMAIL: list(GMAIL_ANSWERS),
        CALENDAR: list(CALENDAR_ANSWERS),
        GITHUB: list(GITHUB_ANSWERS),
        SERPAPI: list(SERPAPI_ANSWERS),
        YT2TXT: list(YT2TXT_ANSWERS),
        SITE: list(HTTP_ANSWERS[SITE]),
        HTTP: list(HTTP_ANSWERS[HTTP]),
        FEEDS: list(FEED_ANSWERS),
        MAIL_READ: [],  # answered by ``tests.builtin.mail_broker``, not by recordings
        MAIL_SEND: [],
    }


# ------------------------------------------------------------------ email (IMAP and SMTP)


def inbox_message(n: int) -> bytes:
    """Message ``n`` of the fake inbox: plain text, from Alice."""
    return (
        f"From: Alice <alice@example.com>\r\nTo: agent@example.test\r\n"
        f"Subject: Note {n}\r\nDate: Mon, 16 Nov 2026 09:0{n}:00 +0000\r\n"
        f"Message-ID: <note-{n}@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\nHello {n} from Alice\r\n"
    ).encode()


def sent_message(key: str) -> bytes:
    """The copy ``email.send`` files in the sent mailbox for ``key``."""
    return (
        f"From: agent@example.test\r\nTo: bob@example.com\r\nSubject: Weekly report\r\n"
        f"Message-ID: {email.message_id(key)}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\nThe weekly numbers are below.\r\n"
    ).encode()
