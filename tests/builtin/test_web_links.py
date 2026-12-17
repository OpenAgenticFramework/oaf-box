# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``web.fetch``'s links: absolute http(s) URLs, in page order, each once (#55)."""

from oaf_box.builtin.web import MAX_LINKS, page_links, page_text

BASE = "https://news.example.com/list/page?p=1"


def test_links_come_back_absolute_and_only_http() -> None:
    html = """<html><body>
      <a href="/item?id=1">One</a>
      <a href="https://other.example.org/a#top">Two</a>
      <a href="//cdn.example.net/x">Three</a>
      <a href="rel/four">Four</a>
      <a href="mailto:a@example.com">Mail</a>
      <a href="javascript:alert(1)">JS</a>
      <a href="ftp://example.com/f">FTP</a>
      <a>No href</a>
    </body></html>"""
    links, cut = page_links(html, BASE)
    assert links == [
        {"text": "One", "url": "https://news.example.com/item?id=1"},
        {"text": "Two", "url": "https://other.example.org/a"},
        {"text": "Three", "url": "https://cdn.example.net/x"},
        {"text": "Four", "url": "https://news.example.com/list/rel/four"},
    ]
    assert cut is False


def test_base_href_is_used_and_resolved_against_the_page() -> None:
    html = '<head><base href="/root/"></head><a href="a">A</a>'
    assert page_links(html, BASE)[0] == [{"text": "A", "url": "https://news.example.com/root/a"}]


def test_duplicates_keep_the_first_text_and_fragments_do_not_make_new_links() -> None:
    html = '<a href="/x#one">First</a><a href="/x">Second</a><a href="/x#two">Third</a>'
    assert page_links(html, BASE)[0] == [{"text": "First", "url": "https://news.example.com/x"}]


def test_text_is_collapsed_and_capped() -> None:
    html = '<a href="/x">  lots \n of   <b>space</b> ' + "y" * 300 + "</a>"
    (link,), _ = page_links(html, BASE)
    assert link["text"].startswith("lots of space y") and len(link["text"]) == 200


def test_six_hundred_links_return_five_hundred_and_cut() -> None:
    html = "".join(f'<a href="/p/{i}">{i}</a>' for i in range(600))
    links, cut = page_links(html, BASE)
    assert len(links) == MAX_LINKS == 500 and cut is True
    assert links[-1]["url"] == "https://news.example.com/p/499"


def test_exactly_five_hundred_is_not_cut() -> None:
    html = "".join(f'<a href="/p/{i}">{i}</a>' for i in range(500))
    assert page_links(html, BASE)[1] is False


def test_anchors_in_skipped_blocks_are_not_links() -> None:
    html = (
        '<script>var s="<a href=/s>S</a>"</script><template><a href="/t">T</a></template>'
        '<svg><a href="/v">V</a></svg><noscript><a href="/n">N</a></noscript>'
        '<a href="/ok">OK</a>'
    )
    assert [link["url"] for link in page_links(html, BASE)[0]] == ["https://news.example.com/ok"]


def test_odd_hrefs() -> None:
    html = (
        '<a href="  /spaced  ">S</a><a href="">E</a><a href="#frag">F</a>'
        '<a href="/q?' + "x" * 2100 + '">Long</a><a href="http://[::1">Bad</a>'
    )
    assert page_links(html, BASE)[0] == [
        {"text": "S", "url": "https://news.example.com/spaced"},
        {"text": "E", "url": BASE},
    ]


def test_page_text_is_unchanged_by_links() -> None:
    html = '<title>T</title><p>Hello <a href="/x">there</a></p>'
    assert page_text(html) == ("T", "Hello there")


def test_unsafe_characters_are_percent_encoded_and_encoded_ones_kept() -> None:
    """A browser encodes a space or a non-ASCII letter in a link; sent raw, the request line is
    refused and the site reads as unreachable."""
    html = '<a href="/My Report.pdf">R</a><a href="/a%20b?q=x y">Q</a><a href="/café">C</a>'
    assert [link["url"] for link in page_links(html, BASE)[0]] == [
        "https://news.example.com/My%20Report.pdf",
        "https://news.example.com/a%20b?q=x%20y",
        "https://news.example.com/caf%C3%A9",
    ]
