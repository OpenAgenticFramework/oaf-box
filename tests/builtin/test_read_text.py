# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``files.read_text`` (oaf-box#16): a run file's text, read in the agent's process and parsed in
the box, with the PDF pages that gave no text named by their place in the file."""

import io
import time
from dataclasses import replace

import pytest
from pypdf import PdfReader, PdfWriter

from oaf_box.agent.errors import BoxStop, Refused, Unreachable
from oaf_box.builtin import files
from oaf_box.builtin._route import Failure
from oaf_box.library import runner as library_runner
from tests.builtin.conftest import EXAMPLE_FILE_ID, SAMPLE_PDF, Box

TYPED = "Refund policy: thirty days from delivery."
OTHER = "fil_" + "1" * 32


def _pdf(pages: list[str]) -> bytes:
    """A PDF made here: ``"text"`` is the typed sample page, ``"blank"`` a page with no text, as
    a scanned page reads to a text extractor."""
    typed = PdfReader(SAMPLE_PDF).pages[0]
    writer = PdfWriter()
    for page in pages:
        if page == "text":
            writer.add_page(typed)
        else:
            writer.add_blank_page(width=612, height=792)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


async def _read(box: Box, data: bytes) -> dict[str, object]:
    box.files.held[OTHER] = data
    result = await box.call("files.read_text", {"file_id": OTHER})
    assert result.error is None and result.output is not None, result.error
    assert result.untrusted is True
    return result.output


@pytest.mark.parametrize(
    ("pages", "missing"),
    [(["text", "blank"], [2]), (["blank", "text"], [1]), (["text", "text"], [])],
)
async def test_a_mixed_pdf_names_the_pages_that_gave_no_text(
    box: Box, pages: list[str], missing: list[int]
) -> None:
    output = await _read(box, _pdf(pages))
    assert output["format"] == "pdf"
    assert output["pages_without_text"] == missing
    assert str(output["text"]).count(TYPED) == pages.count("text")
    assert output["truncated"] is False


async def test_a_pdf_with_no_text_at_all_is_an_answer_naming_every_page(box: Box) -> None:
    """A wholly scanned PDF is not an error: the agent is told every page gave nothing, so it
    can say so instead of answering from an empty document."""
    output = await _read(box, _pdf(["blank", "blank", "blank"]))
    assert (output["text"], output["pages_without_text"]) == ("", [1, 2, 3])


async def test_other_formats_are_read_and_name_no_pages(box: Box) -> None:
    """The tool is given an id only, so the format is read from the content: a PDF or Office
    signature, else text."""
    output = await _read(box, b"name,city\nAda,London\n")
    assert output["format"] == "text" and "London" in str(output["text"])
    assert output["pages_without_text"] == []


async def test_long_text_is_cut_and_says_so(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(library_runner, "MAX_READ_TEXT_CHARS", 10)
    output = await _read(box, _pdf(["text"]))
    assert output["text"] == TYPED[:10] and output["truncated"] is True


async def test_the_bounds_are_refused_as_too_large(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.files.held[OTHER] = _pdf(["text", "text", "text"])
    monkeypatch.setattr(library_runner, "MAX_READ_TEXT_PAGES", 2)
    pages = await box.call("files.read_text", {"file_id": OTHER})
    assert pages.error is not None and pages.error.code == "tool.file_too_large"
    assert "2 pages" in pages.error.message
    monkeypatch.setattr(library_runner, "MAX_READ_TEXT_BYTES", 10)
    size = await box.call("files.read_text", {"file_id": OTHER})
    assert size.error is not None and size.error.code == "tool.file_too_large"
    assert "10 bytes" in size.error.message


async def test_an_unreadable_file_says_why_and_nothing_it_holds(box: Box) -> None:
    box.files.held[OTHER] = b"%PDF-1.4\nsecret words, not a PDF body"
    result = await box.call("files.read_text", {"file_id": OTHER})
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert "pdf_unreadable" in result.error.message
    assert "secret" not in result.error.message


async def test_a_reader_failing_in_a_way_it_does_not_name_is_still_a_result(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise IndexError("deep in the reader")

    monkeypatch.setattr(library_runner, "parse", broken)
    result = await box.call("files.read_text", {"file_id": EXAMPLE_FILE_ID})
    assert result.error is not None and result.error.code == "tool.input_invalid"
    assert "deep" not in result.error.message


async def test_a_slow_parse_answers_at_the_deadline(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(*args: object, **kwargs: object) -> None:
        time.sleep(0.5)

    monkeypatch.setattr(library_runner, "parse", slow)
    monkeypatch.setattr(library_runner, "READ_TEXT_TIMEOUT_S", 0.05)
    result = await box.call("files.read_text", {"file_id": EXAMPLE_FILE_ID})
    assert result.error is not None and result.error.code == "tool.file_too_large"
    assert "too long" in result.error.message


async def test_a_refusal_is_a_result_and_a_stop_is_raised(box: Box) -> None:
    given = {"file_id": EXAMPLE_FILE_ID}
    missing = await box.call("files.read_text", {"file_id": OTHER})
    assert missing.error is not None and missing.error.code == "file.not_found"
    box.files.refusal = Unreachable(503, "down")
    lost = await box.call("files.read_text", given)
    assert lost.error is not None and lost.error.code == "platform.unavailable"
    box.files.refusal = Refused("auth.forbidden", status=403)
    refused = await box.call("files.read_text", given)
    assert refused.error is not None and refused.error.code == "auth.forbidden"
    box.files.refusal = BoxStop("stale fencing")
    with pytest.raises(BoxStop):
        await box.call("files.read_text", given)
    box.runner._files = None
    absent = await box.call("files.read_text", given)
    assert absent.error is not None and absent.error.code == "platform.unavailable"


async def test_bad_input_is_refused_before_any_call(box: Box) -> None:
    for given in (
        {},
        {"file_id": "fil_../../v1/runs"},
        {"file_id": EXAMPLE_FILE_ID + "\n"},
        {"file_id": EXAMPLE_FILE_ID, "x": 1},
    ):
        result = await box.call("files.read_text", given)
        assert result.error is not None and result.error.code == "tool.input_invalid", given
    assert box.files.calls == 0


async def test_a_strangers_package_never_reaches_the_run_files(box: Box) -> None:
    """A tool of the same name from another publisher runs as that package's own code."""
    tools = box.runner._tools
    ours = tools[("files.read_text", 1)]
    theirs = ours.descriptor.model_copy(update={"package": "acme/builtin"})
    tools[("files.read_text", 1)] = replace(ours, descriptor=theirs)
    result = await box.call("files.read_text", {"file_id": EXAMPLE_FILE_ID})
    assert result.error is not None
    assert box.files.calls == 0


def test_it_never_runs_as_package_code() -> None:
    with pytest.raises(Failure):
        files.read_text({"file_id": EXAMPLE_FILE_ID})
