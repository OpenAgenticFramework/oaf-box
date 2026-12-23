# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``parsers`` and ``chunker``: every sample format to text, the bounds, and the chunk shape."""

import io
import zipfile
from pathlib import Path

import pytest

from oaf_box.ingestion import parsers
from oaf_box.ingestion.chunker import OVERLAP, TARGET, chunk, count_tokens
from oaf_box.ingestion.parsers import Unparseable, parse

SAMPLES = Path(__file__).parent / "samples"


@pytest.mark.parametrize(
    ("name", "kind", "says", "never"),
    [
        ("policy.pdf", "pdf", "Refund policy: thirty days from delivery.", None),
        ("returns.docx", "docx", "# Returns\n\nCustomers may return any item within", None),
        ("prices.xlsx", "xlsx", "Premium\t29", None),
        ("stores.csv", "csv", "city: Santiago; opening hours: 10-20", None),
        ("faq.html", "html", "# Delivery\n\nOrders ship within two working days.", "hidden"),
        ("garantia-es.txt", "text", "garantía de dos años", None),
    ],
)
def test_each_sample_format_parses_to_text(
    name: str, kind: str, says: str, never: str | None
) -> None:
    parsed = parse((SAMPLES / name).read_bytes(), name=name)
    assert parsed.format == kind
    assert says in parsed.text
    if never is not None:
        assert never not in parsed.text  # a script's text is not page text


def test_the_format_is_read_from_the_content_not_the_name() -> None:
    """A PDF named ``.txt`` is a PDF, and a Word file named ``.csv`` is Word: the reader is chosen
    by the bytes' signature first."""
    assert parse((SAMPLES / "policy.pdf").read_bytes(), name="notes.txt").format == "pdf"
    assert parse((SAMPLES / "returns.docx").read_bytes(), name="table.csv").format == "docx"


def _office_with(part: str, body: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(part, body)
    return buffer.getvalue()


def test_an_office_part_with_a_dtd_is_refused_before_it_is_parsed() -> None:
    laughs = (
        b'<?xml version="1.0"?><!DOCTYPE lol [<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b"<w:body><w:p><w:r><w:t>&lol2;</w:t></w:r></w:p></w:body></w:document>"
    )
    with pytest.raises(Unparseable) as refused:
        parse(_office_with("word/document.xml", laughs))
    assert refused.value.reason == "xml_dtd_refused"
    # The same declaration in UTF-16, where a byte search for it would not match.
    with pytest.raises(Unparseable) as wide:
        parse(_office_with("word/document.xml", laughs.decode().encode("utf-16")))
    assert wide.value.reason == "xml_dtd_refused"


def test_an_archive_that_inflates_past_the_bound_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = (SAMPLES / "returns.docx").read_bytes()
    monkeypatch.setattr(parsers, "MAX_INFLATED_BYTES", 100)
    with pytest.raises(Unparseable) as refused:
        parse(data)
    assert refused.value.reason == "source_too_large"


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"%PDF-1.4\nthis is not a PDF body", "pdf_unreadable"),
        (b"PK\x03\x04 not a zip", "office_unreadable"),
        (b"\x00\x01\x02binary", "not_text"),
        (b"   \n\n  ", "no_text"),
        (_office_with("other.xml", b"<x/>"), "format_unsupported"),
    ],
)
def test_what_cannot_be_read_is_unparseable_with_a_reason(data: bytes, reason: str) -> None:
    with pytest.raises(Unparseable) as refused:
        parse(data, name="upload")
    assert refused.value.reason == reason


# --- the chunker ------------------------------------------------------------------------------


def _pdf_of(pages: list[str]) -> bytes:
    """A PDF made here: ``"text"`` is the typed page of ``policy.pdf``, ``"blank"`` a page with
    nothing on it, as a scanned page reads to a text extractor."""
    from pypdf import PdfReader, PdfWriter

    typed = PdfReader(SAMPLES / "policy.pdf").pages[0]
    writer = PdfWriter()
    for page in pages:
        if page == "text":
            writer.add_page(typed)
        else:
            writer.add_blank_page(width=612, height=792)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize(
    ("pages", "missing"),
    [
        (["text", "blank"], (2,)),
        (["blank", "text"], (1,)),
        (["blank", "text", "blank", "text"], (1, 3)),
        (["text", "text"], ()),
    ],
)
def test_a_pdf_names_the_pages_that_gave_no_text(
    pages: list[str], missing: tuple[int, ...]
) -> None:
    """oaf-box#32: the text is the typed pages only, and the pages that gave none are named by
    their place in the source, so the order of the pages changes the answer."""
    parsed = parse(_pdf_of(pages), name="mixed.pdf")
    assert parsed.pages_without_text == missing
    assert parsed.text.count("Refund policy: thirty days from delivery.") == pages.count("text")


def test_a_pdf_with_no_text_on_any_page_is_still_refused() -> None:
    with pytest.raises(Unparseable) as refused:
        parse(_pdf_of(["blank", "blank"]), name="scan.pdf")
    assert refused.value.reason == "no_text"


def test_other_formats_name_no_pages() -> None:
    assert parse((SAMPLES / "stores.csv").read_bytes(), name="stores.csv").pages_without_text == ()


def test_tokens_are_counted_conservatively() -> None:
    assert count_tokens("") == 0
    assert count_tokens("abcdefgh") == 2  # four characters a token
    assert count_tokens("a, b, c.") == 6  # a token per word and per mark


def test_chunks_stay_within_the_target_and_overlap_their_neighbours() -> None:
    paragraphs = [" ".join(f"p{p}w{w}" for w in range(60)) for p in range(40)]
    chunks = chunk("\n\n".join(paragraphs))
    assert len(chunks) > 3
    assert all(count_tokens(c) <= TARGET + OVERLAP for c in chunks)
    for before, after in zip(chunks, chunks[1:], strict=False):
        # The next chunk starts with the last words of this one, about OVERLAP tokens of them.
        first, last = after.split(), before.split()
        shared = next(k for k in range(len(last), 0, -1) if first[:k] == last[-k:])
        assert OVERLAP // 2 <= count_tokens(" ".join(last[-shared:])) <= OVERLAP
    # Nothing is lost: every word of the text is in some chunk.
    assert {w for p in paragraphs for w in p.split()} <= {w for c in chunks for w in c.split()}


def test_a_heading_starts_a_chunk_and_a_long_paragraph_is_cut_at_sentences() -> None:
    sentence = "This sentence has exactly seven words. "
    text = "Intro line.\n\n# Section two\n\n" + sentence * 200
    chunks = chunk(text)
    assert chunks[0] == "Intro line."
    assert chunks[1].startswith("Intro line.\n\n# Section two")  # the overlap, then the heading
    assert all(count_tokens(c) <= TARGET + OVERLAP for c in chunks)
    assert all(c.rstrip().endswith(".") for c in chunks[1:])  # cut at sentence ends
