# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``web.fetch`` (read): one page from one of the agent's allowed hosts, as readable text.

It reaches only hosts the agent allows, each through its credential-free route (C41): an address
in place of a name is ``tool.address_literal`` and a host with no route ``tool.host_not_allowed``,
both before anything is sent. A redirect to another allowed host is followed, at most five
(``get_following``, M05 A2). HTML is reduced to its text (scripts, styles and markup left out); any
other text type is returned as it is.

A page that answers an HTTP error (400 or above) fails the call, naming the host and the status:
``tool.page_not_found`` for 404 and 410, ``tool.page_refused`` for any other 4xx, and
``platform.unavailable`` for a 5xx (OpenAgenticFramework#55). A site that refuses the request (403)
or is down (502) is not a page, and its error page's text read as one let an agent answer with
nothing as if it had read the site. A refusal by the broker keeps its own code and names the host
too; a site the person did not allow is ``tool.host_denied`` (``_route.Asking``).

At most ``MAX_PAGE_BYTES`` are read and ``MAX_TEXT_CHARS`` of text returned. A page cut at either
says so twice: ``truncated: true``, and a note at the end of its text naming how much of how much
the model got (OpenAgenticFramework#758).

A page also returns its links (OpenAgenticFramework#55): each ``<a href>`` outside a skipped block,
in page order, as ``{text, url}``. The URL is absolute, resolved against the page's ``<base href>``
and the address the page was finally read from; only ``http`` and ``https``, without the fragment,
each URL once with its first text. At most ``MAX_LINKS`` are returned (``truncated`` says when more
were found), text is cut at ``MAX_LINK_TEXT`` characters and a URL longer than ``MAX_LINK_URL`` is
left out. The page's text is the same with or without them.
"""

from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urldefrag, urljoin, urlsplit, urlunsplit

from ._route import Failure, get_following, split_url, text

MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
MAX_LINKS = 500
MAX_LINK_TEXT = 200
MAX_LINK_URL = 2048
_URL_SAFE = "%/:@!$&'()*+,;=~-._?[]"
_SKIPPED = frozenset({"script", "style", "noscript", "template", "svg"})
_BLOCKS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section"})


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False
        self.base: str | None = None
        self.anchors: list[tuple[str, list[str]]] = []
        self._anchor: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIPPED:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in _BLOCKS:
            self.parts.append("\n")
        if self._skip:
            return
        href = dict(attrs).get("href")
        if tag == "base" and self.base is None and href is not None:
            self.base = href
        elif tag == "a":
            self._anchor = None
            if href is not None:
                self._anchor = []
                self.anchors.append((href, self._anchor))

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "a":
            self._anchor = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)
            if self._anchor is not None:
                self._anchor.append(data)


def page_text(html: str) -> tuple[str, str]:
    """``(title, text)`` of an HTML page."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return " ".join(parser.title.split()), "\n".join(line for line in lines if line)


def page_links(html: str, base: str) -> tuple[list[dict[str, str]], bool]:
    """``(links, cut)`` of an HTML page read from ``base``: ``cut`` when more than ``MAX_LINKS``
    distinct links were found."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    if parser.base is not None:
        base = _absolute(base, parser.base) or base
    links: dict[str, str] = {}
    for href, parts in parser.anchors:
        url = _absolute(base, href)
        if url is None or url in links:
            continue
        if len(links) == MAX_LINKS:
            return [{"text": t, "url": u} for u, t in links.items()], True
        links[url] = " ".join("".join(parts).split())[:MAX_LINK_TEXT]
    return [{"text": t, "url": u} for u, t in links.items()], False


def _absolute(base: str, href: str) -> str | None:
    """``href`` resolved against ``base`` without its fragment, or ``None`` when it is not an
    http(s) URL, is longer than ``MAX_LINK_URL`` or does not parse."""
    try:
        parts = urlsplit(urldefrag(urljoin(base, href.strip())).url)
    except ValueError:
        return None
    # As a browser does: a space or a non-ASCII letter in the path or query is percent-encoded
    # (sent raw, the request line is refused), and what is already encoded stays as it is.
    url = urlunsplit(
        parts._replace(
            path=quote(parts.path, safe=_URL_SAFE), query=quote(parts.query, safe=_URL_SAFE)
        )
    )
    if parts.scheme not in ("http", "https") or len(url) > MAX_LINK_URL:
        return None
    return url


def fetch(given: dict[str, Any]) -> dict[str, Any]:
    answer = get_following(str(given["url"]), max_bytes=MAX_PAGE_BYTES)
    host = split_url(str(given["url"]))[0]
    broker = answer.broker_code()
    if broker is not None:
        raise Failure(broker, f"could not read {host}: {broker} (HTTP {answer.status})")
    if answer.status in (404, 410):
        raise Failure(
            "tool.page_not_found",
            f"could not read {host}: the page was not found (HTTP {answer.status})",
        )
    if 400 <= answer.status < 500:
        raise Failure(
            "tool.page_refused",
            f"could not read {host}: the site refused the request (HTTP {answer.status})",
        )
    if answer.status >= 400:
        raise Failure("platform.unavailable", f"could not read {host} (HTTP {answer.status})")
    kind = answer.headers.get("content-type", "").split(";")[0].strip().lower()
    body = text(answer.body)
    title = ""
    links: list[dict[str, str]] = []
    links_cut = False
    if kind in ("text/html", "application/xhtml+xml") or (not kind and "<html" in body[:2048]):
        links, links_cut = page_links(body, answer.url or str(given["url"]))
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
        "links": links,
        "truncated": cut or links_cut,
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
