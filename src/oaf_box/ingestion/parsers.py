# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Text out of a knowledge source's bytes: PDF, Word, spreadsheets, CSV, HTML and plain text
(ADR 0005 rule 7: parsing happens in the box, never in a platform process).

**Parser choice and licences** (the allowlist in ``scripts/check_licences.py``):

* PDF: ``pypdf`` (BSD-3-Clause), pure Python, no native code and no network.
* Word (``.docx``) and spreadsheets (``.xlsx``): the standard library. Both are ZIP archives of
  XML; the text is in ``word/document.xml`` and in ``xl/sharedStrings.xml`` plus the sheets.
  Reading them directly needs no dependency, and no XML library is asked to resolve anything:
  a part that declares a DTD, or is not 8-bit encoded (where that check could not see one), is
  refused outright (neither format ever has one), which closes entity expansion and external
  entities before the parser sees them.
* CSV, HTML and plain text: the standard library (``csv``, ``html.parser``).

**Bounded.** A source is read whole into memory, so every reader is bounded: a ZIP part larger
than ``MAX_PART_BYTES`` once inflated, an archive of more than ``MAX_PARTS`` members or one whose
parts inflate past ``MAX_INFLATED_BYTES`` in all, and text past ``MAX_TEXT_CHARS`` are refused as
unparseable rather than read. Every refusal is ``Unparseable`` with a short machine reason (the
set's ``reason_code``); nothing a document says reaches a message.

**Paragraphs and headings survive.** The chunker splits on blank lines and on lines that start
with ``#``, so each parser writes one paragraph per block and marks a heading it can recognise
(an HTML ``h1``-``h6``, a Word ``Heading`` or ``Title`` style) as ``# text``.
"""

import csv
import io
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from xml.etree import ElementTree

__all__ = [
    "MAX_INFLATED_BYTES",
    "MAX_PARTS",
    "MAX_PART_BYTES",
    "MAX_TEXT_CHARS",
    "Parsed",
    "Unparseable",
    "parse",
]

MAX_PART_BYTES = 64 * 1024 * 1024
MAX_INFLATED_BYTES = 256 * 1024 * 1024
MAX_PARTS = 10_000
MAX_TEXT_CHARS = 20_000_000

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_DTD = re.compile(rb"<!DOCTYPE|<!ENTITY", re.IGNORECASE)
_HEADING_STYLE = re.compile(r"^(heading\s*\d|title)$", re.IGNORECASE)


class Unparseable(Exception):
    """The source cannot be read as text. ``reason`` is a short code (``[a-z][a-z0-9_.]*``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Parsed:
    """A source's text and the format it was read as.

    ``pages_without_text`` names, by their 1-based page number in the source, the PDF pages that
    gave no text: a scanned page, a page that is only an image, or a blank page. ``text`` holds
    the other pages only, so a reader that ignores this list takes part of a document for all of
    it. Always empty for every other format."""

    text: str
    format: str
    pages_without_text: tuple[int, ...] = ()


def _bounded(text: str) -> str:
    if len(text) > MAX_TEXT_CHARS:
        raise Unparseable("source_too_large")
    return text


# --------------------------------------------------------------------------------- detection


def _kind(data: bytes, name: str, content_type: str | None) -> str:
    """Which reader: by content first (a PDF or ZIP signature), then by the declared type and the
    name's extension. A ZIP is Word or a spreadsheet by what it holds, never by its name."""
    lowered = name.lower()
    declared = (content_type or "").split(";")[0].strip().lower()
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        return "zip"
    if declared == "text/csv" or lowered.endswith(".csv"):
        return "csv"
    head = data[:1024].lstrip().lower()
    if (
        declared in ("text/html", "application/xhtml+xml")
        or lowered.endswith((".html", ".htm"))
        or head.startswith((b"<!doctype html", b"<html"))
    ):
        return "html"
    return "text"


def _decode(data: bytes) -> str:
    """UTF-8 (a byte-order mark dropped), else UTF-16 when it says so; binary is refused."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            raise Unparseable("not_text") from None
    if b"\x00" in data:
        raise Unparseable("not_text")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise Unparseable("not_text") from None


# ------------------------------------------------------------------------------------ readers


def _pdf(data: bytes, max_pages: int | None = None) -> tuple[str, tuple[int, ...]]:
    """The text of the pages that have some, and the numbers of those that have none. A PDF of
    more than ``max_pages`` pages is refused (``too_many_pages``) before any page is read."""
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise Unparseable("pdf_encrypted")
        if max_pages is not None and len(reader.pages) > max_pages:
            raise Unparseable("too_many_pages")
        pages: list[str] = []
        size = 0
        for page in reader.pages:
            text = page.extract_text() or ""
            size += len(text)
            if size > MAX_TEXT_CHARS:
                raise Unparseable("source_too_large")
            pages.append(text.strip())
    except Unparseable:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError, OSError, RecursionError):
        raise Unparseable("pdf_unreadable") from None
    missing = tuple(number for number, text in enumerate(pages, start=1) if not text)
    return "\n\n".join(p for p in pages if p), missing


def _part(archive: zipfile.ZipFile, name: str) -> ElementTree.Element | None:
    """One XML part of an archive, bounded and with no DTD, parsed; ``None`` when absent."""
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_PART_BYTES:
        raise Unparseable("source_too_large")
    with archive.open(info) as handle:
        raw = handle.read(MAX_PART_BYTES + 1)
    if len(raw) > MAX_PART_BYTES:
        raise Unparseable("source_too_large")
    # A NUL byte means a UTF-16 or UTF-32 part, in which the DTD check below could not see a
    # declaration; neither format writes one, so it is refused with the DTD.
    if b"\x00" in raw or _DTD.search(raw):
        raise Unparseable("xml_dtd_refused")
    try:
        return ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise Unparseable("office_unreadable") from None


def _docx(body: ElementTree.Element) -> str:
    blocks: list[str] = []
    for paragraph in body.iter(f"{_W}p"):
        text = "".join(
            node.text or "" if node.tag == f"{_W}t" else "\t" if node.tag == f"{_W}tab" else "\n"
            for node in paragraph.iter()
            if node.tag in (f"{_W}t", f"{_W}tab", f"{_W}br")
        ).strip()
        if not text:
            continue
        style = paragraph.find(f"{_W}pPr/{_W}pStyle")
        name = "" if style is None else style.get(f"{_W}val", "")
        blocks.append(f"# {text}" if _HEADING_STYLE.match(name) else text)
    return "\n\n".join(blocks)


def _cell_text(cell: ElementTree.Element, shared: list[str]) -> str:
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{_S}t"))
    value = cell.find(f"{_S}v")
    raw = "" if value is None or value.text is None else value.text
    if kind == "s":
        try:
            return shared[int(raw)]
        except (ValueError, IndexError):
            raise Unparseable("office_unreadable") from None
    return raw


def _xlsx(archive: zipfile.ZipFile) -> str:
    strings = _part(archive, "xl/sharedStrings.xml")
    shared = (
        []
        if strings is None
        else ["".join(t.text or "" for t in si.iter(f"{_S}t")) for si in strings.iter(f"{_S}si")]
    )
    sheets = sorted(
        (n for n in archive.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
        key=lambda n: int(re.sub(r"\D", "", n)),
    )
    blocks: list[str] = []
    for number, name in enumerate(sheets, start=1):
        sheet = _part(archive, name)
        if sheet is None:
            continue
        rows = []
        for row in sheet.iter(f"{_S}row"):
            cells = [_cell_text(c, shared).strip() for c in row.iter(f"{_S}c")]
            if any(cells):
                rows.append("\t".join(cells))
        if rows:
            blocks.append(f"# Sheet {number}\n\n" + "\n".join(rows))
    return "\n\n".join(blocks)


def _office(data: bytes) -> tuple[str, str]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError):
        raise Unparseable("office_unreadable") from None
    with archive:
        members = archive.infolist()
        if len(members) > MAX_PARTS or sum(m.file_size for m in members) > MAX_INFLATED_BYTES:
            raise Unparseable("source_too_large")
        try:
            document = _part(archive, "word/document.xml")
            if document is not None:
                return _docx(document), "docx"
            if "xl/workbook.xml" in archive.namelist():
                return _xlsx(archive), "xlsx"
        except (zipfile.BadZipFile, EOFError, OSError, RuntimeError):
            # RuntimeError: an encrypted member; OSError and EOFError: a broken stream.
            raise Unparseable("office_unreadable") from None
    raise Unparseable("format_unsupported")


def _csv(text: str) -> str:
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error:
        raise Unparseable("csv_unreadable") from None
    if not rows:
        return ""
    header, body = rows[0], rows[1:]
    if not body:
        return ", ".join(header)
    # One line per row, each value named by its column: a chunk cut mid-table still says what
    # every number is.
    return "\n".join(
        "; ".join(f"{h}: {v}" if h else v for h, v in zip(header, row, strict=False) if v)
        for row in body
        if any(row)
    )


class _Html(HTMLParser):
    """Text of an HTML page: script, style and template content dropped, block elements as
    paragraph breaks, headings as ``# ``."""

    _SKIP = frozenset({"script", "style", "template", "noscript", "head"})
    _BLOCK = frozenset(
        {"p", "div", "section", "article", "li", "tr", "br", "table", "ul", "ol", "pre"}
        | {"blockquote", "header", "footer", "main", "nav", "aside", "dd", "dt", "figure"}
    )
    _HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._current: list[str] = []
        self._skipping = 0
        self._heading = False

    def _flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._current)).strip()
        if text:
            self.blocks.append(f"# {text}" if self._heading else text)
        self._current = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skipping += 1
        elif tag in self._HEADINGS:
            self._flush()
            self._heading = True
        elif tag in self._BLOCK:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skipping = max(0, self._skipping - 1)
        elif tag in self._HEADINGS:
            self._flush()
            self._heading = False
        elif tag in self._BLOCK:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self._current.append(data)

    def text(self) -> str:
        self._flush()
        return "\n\n".join(self.blocks)


def _html(text: str) -> str:
    reader = _Html()
    try:
        reader.feed(text)
        reader.close()
    except (AssertionError, ValueError):
        raise Unparseable("html_unreadable") from None
    return reader.text()


def _text(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).strip()


def parse(
    data: bytes,
    *,
    name: str = "",
    content_type: str | None = None,
    max_pages: int | None = None,
    allow_empty: bool = False,
) -> Parsed:
    """The text of one source. ``Unparseable`` when it cannot be read, or holds no text unless
    ``allow_empty`` (a PDF whose every page is scanned then answers empty text and names every
    page). ``max_pages`` bounds a PDF's pages."""
    kind = _kind(data, name, content_type)
    if kind == "pdf":
        text, missing = _pdf(data, max_pages)
        parsed = Parsed(text, "pdf", missing)
    elif kind == "zip":
        text, office = _office(data)
        parsed = Parsed(text, office)
    elif kind == "csv":
        parsed = Parsed(_csv(_decode(data)), "csv")
    elif kind == "html":
        parsed = Parsed(_html(_decode(data)), "html")
    else:
        parsed = Parsed(_text(_decode(data)), "text")
    if not _bounded(parsed.text).strip() and not allow_empty:
        raise Unparseable("no_text")
    return parsed


def blocks(text: str) -> Iterator[str]:
    """The paragraphs of parsed text, in order (what the chunker reads)."""
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if block:
            yield block
