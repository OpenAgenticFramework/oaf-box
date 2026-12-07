# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Chunks of about 500 tokens with 50 of overlap, cut on heading and paragraph bounds (phase 3
Task 4b; ADR 0005 rule 2), and the token count of a text.

**Tokens are estimated, conservatively.** The box carries no model tokenizer (each provider has
its own, and the vocabularies are fetched files), so a text counts as the larger of two estimates:
one token per four characters, and one per word or punctuation mark. Both run high for English
prose against the common tokenizers, so a set is never reported smaller than it is -- the mode
decision (ADR 0005 rule 1: the prompt only up to 20,000 tokens) errs towards searching.

**Where a chunk ends.** Paragraphs (blocks between blank lines) are added to a chunk while it stays
within ``TARGET`` tokens. A heading (a block starting ``#``) closes the chunk before it, so a
section starts a chunk. A single paragraph over ``TARGET`` is cut at sentence ends, and a sentence
over it at words. Each chunk after the first starts with the last ``OVERLAP`` tokens' worth of
words of the chunk before it, so a fact split across the cut is whole in one of them.
"""

import math
import re
from collections.abc import Iterator

from oaf_box.ingestion.parsers import blocks

__all__ = ["OVERLAP", "TARGET", "chunk", "count_tokens"]

TARGET = 500
OVERLAP = 50

_PIECES = re.compile(r"\w+|[^\w\s]")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def count_tokens(text: str) -> int:
    """The estimated token count of ``text`` (see the module's note)."""
    if not text:
        return 0
    return max(math.ceil(len(text) / 4), len(_PIECES.findall(text)))


def _pieces(block: str, target: int) -> Iterator[str]:
    """``block`` in parts of at most ``target`` tokens: whole if it fits, else by sentences,
    else by words."""
    if count_tokens(block) <= target:
        yield block
        return
    sentences = _SENTENCE_END.split(block)
    if len(sentences) > 1:
        for sentence in sentences:
            yield from _pieces(sentence, target)
        return
    current: list[str] = []
    for word in block.split():
        if current and count_tokens(" ".join([*current, word])) > target:
            yield " ".join(current)
            current = []
        if count_tokens(word) > target:
            # One "word" longer than a chunk (a run of characters with no space): cut it.
            step = target * 4
            yield from (word[i : i + step] for i in range(0, len(word), step))
            continue
        current.append(word)
    if current:
        yield " ".join(current)


def _tail(text: str, tokens: int) -> str:
    """The last words of ``text`` that fit in ``tokens``."""
    words = text.split()
    kept: list[str] = []
    for word in reversed(words):
        if count_tokens(" ".join([word, *kept])) > tokens:
            break
        kept.insert(0, word)
    return " ".join(kept)


def chunk(text: str, *, target: int = TARGET, overlap: int = OVERLAP) -> list[str]:
    """``text`` as chunks of about ``target`` tokens, ``overlap`` tokens shared between
    neighbours, cut on heading and paragraph bounds."""
    if overlap >= target:
        raise ValueError("the overlap must be smaller than a chunk")
    chunks: list[str] = []
    current: list[str] = []
    carried = ""

    def close() -> None:
        nonlocal current, carried
        body = "\n\n".join(current)
        if body.strip():
            chunks.append(f"{carried}\n\n{body}" if carried else body)
            carried = _tail(body, overlap)
        current = []

    room = target - overlap  # the carried overlap is part of every chunk after the first
    for block in blocks(text):
        if block.startswith("#") and current:
            close()
        for piece in _pieces(block, room):
            if current and count_tokens("\n\n".join([*current, piece])) > room:
                close()
            current.append(piece)
    close()
    return chunks
