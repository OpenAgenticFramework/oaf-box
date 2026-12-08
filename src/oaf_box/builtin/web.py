# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``web.fetch`` (read): one page from one of the agent's allowed hosts, as readable text.

It reaches only hosts the agent allows, each through its credential-free route (C41): an address
in place of a name is ``tool.address_literal`` and a host with no route ``tool.host_not_allowed``,
both before anything is sent. A redirect to another allowed host is followed, at most five
(``get_following``, M05 A2). HTML is reduced to its text (scripts, styles and markup left out); any
other text type is returned as it is.

A page that answers an HTTP error (400 or above) fails the call (``platform.unavailable``),
naming the host and the status, as ``rss.read`` does: a site that refuses the request (403) or is
down (502) is not a page, and its error page's text read as one let an agent answer with nothing
as if it had read the site. A refusal by the broker keeps its own code and names the host too.

At most ``MAX_PAGE_BYTES`` are read and ``MAX_TEXT_CHARS`` of text returned. A page cut at either
says so twice: ``truncated: true``, and a note at the end of its text naming how much of how much
the model got (OpenAgenticFramework#758).
"""

from html.parser import HTMLParser
from typing import Any

from ._route import Failure, get_following, split_url, text

MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
_SKIPPED = frozenset({"script", "style", "noscript", "template", "svg"})
_BLOCKS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section"})


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIPPED:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def page_text(html: str) -> tuple[str, str]:
    """``(title, text)`` of an HTML page."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return " ".join(parser.title.split()), "\n".join(line for line in lines if line)


def fetch(given: dict[str, Any]) -> dict[str, Any]:
    answer = get_following(str(given["url"]), max_bytes=MAX_PAGE_BYTES)
    host = split_url(str(given["url"]))[0]
    broker = answer.broker_code()
    if broker is not None:
        raise Failure(broker, f"could not read {host}: {broker} (HTTP {answer.status})")
    if answer.status >= 400:
        raise Failure("platform.unavailable", f"could not read {host} (HTTP {answer.status})")
    kind = answer.headers.get("content-type", "").split(";")[0].strip().lower()
    body = text(answer.body)
    title = ""
    if kind in ("text/html", "application/xhtml+xml") or (not kind and "<html" in body[:2048]):
        title, body = page_text(body)
    elif not (kind.startswith("text/") or kind.endswith(("json", "xml"))):
        raise Failure("tool.output_invalid", "the page is not text")
    cut = len(body) > MAX_TEXT_CHARS or answer.truncated
    shown = body[:MAX_TEXT_CHARS]
    return {
        "url": str(given["url"]),
        "status": answer.status,
        "content_type": kind,
        "title": title,
        "text": shown + _cut_note(len(shown), len(body), answer.truncated) if cut else shown,
        "truncated": cut,
    }


def _cut_note(shown: int, total: int, download_cut: bool) -> str:
    """What the model reads at the end of a page it got only part of (OpenAgenticFramework#758):
    how much it got and of how much, so ``truncated: true`` is not the only sign. When the download
    itself stopped at ``MAX_PAGE_BYTES`` the page's full length is unknown, and the note says so
    rather than giving a total that is only the part read."""
    if download_cut:
        return (
            f"\n\n[truncated: this is the first {shown} characters of the page's text; the page "
            f"is larger than {MAX_PAGE_BYTES} bytes and only its first {MAX_PAGE_BYTES} bytes "
            "were read]"
        )
    return (
        f"\n\n[truncated: this is the first {shown} of {total} characters of the page's text; "
        "the rest was not returned]"
    )
