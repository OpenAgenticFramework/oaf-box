# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The ``knowledge_ingestion`` system task: ``python -m oaf_box.ingestion.task`` (ADR 0005 rule 7;
contract M06 *Knowledge*; phase 3 Task 4b).

M6 starts one system run per knowledge set it builds (oaf-api#49), with the set, its sources and
the tenant's embedding model as the run's input. In the box, this task:

1. reads the run's input (``getRun``, with the run token);
2. reads each source: a text source from the input; a **file** through M18 with the run token
   (``createDownloadLink``, then the bytes, through the API relay); a **URL** only through the
   broker's credential-free route for its host (``free.<host>``, ``OAF_ROUTE_<NAME>``), never a
   socket of its own -- the box has no other route out (ruling 22 of the phase 3 plan). Before a
   file's or a URL's content is read, ``run.input.marked_untrusted`` is reported for it (source
   ``knowledge_file`` or ``knowledge_url``, ``ref`` the source id; M07 rule 7, C65);
3. parses it (``parsers``), chunks it (``chunker``: ~500 tokens, 50 overlap) and counts tokens;
4. embeds the chunks with the tenant's embedding model when the input names one, through the run's
   provider route under the broker with the broker token as the key (the kernel's M04 adapter;
   ADR 0019 rule 1: no provider key enters the box);
5. writes the chunks (``writeKnowledgeChunks``, at most 500 per call) and completes the set
   (``completeKnowledgeSet``) with its token count and embedding model and dimension.

Anything that keeps a source from being read -- a file that cannot be parsed, a URL whose host the
run has no route for, an embedding that fails -- completes the set **failed**, with a short reason
code and nothing a document said. A refusal of the run itself (a stale fencing, a revoked token)
stops the box with nothing more sent, and an API that cannot be reached fails the run; M6 then
fails the set when it hears the run ended without completing it.

**Rulings** (recorded in the pull request):

* The input's shape is oaf-api's ``IngestionInput`` (it is not a kernel contract); ``Ingestion``
  below reads it and refuses anything else (``input_invalid``).
* The embedding provider's wire protocol comes from ``OAF_PROVIDER_PROTOCOL``, beside
  ``OAF_PROVIDER_BASE_URL``. An engine reads it from its spec's ``BoxRoute.protocol``; a system run
  has no engine spec, and guessing a protocol would send a wrong-shaped body with the broker's real
  key. Missing when a model is named: the set fails ``embedding_unavailable``.
* A chunk's ``embedding_model`` is ``<provider_id>/<model_name>``, M6's own key for a model.
"""

import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx
from oaf_kernel.providers.registry import adapter_for
from oaf_kernel.providers.types import EmbedRequest, ModelCapabilities, ModelInfo
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from oaf_box.agent.client import BoxClient, FileTooLarge, new_http_client
from oaf_box.agent.errors import BoxStop, Refused
from oaf_box.builtin._route import Failure, route_name, split_url
from oaf_box.ingestion.chunker import chunk, count_tokens
from oaf_box.ingestion.parsers import Parsed, Unparseable, parse
from oaf_box.library import masking
from oaf_box.library.routes import credential_free_route, route_env_name

__all__ = [
    "EMBED_BATCH",
    "MAX_FILE_BYTES",
    "MAX_URL_BYTES",
    "WRITE_BATCH",
    "Embedder",
    "Ingestion",
    "IngestionFailed",
    "ingest",
    "main",
]

#: The most of one file source the box reads.
MAX_FILE_BYTES = 50 * 1024 * 1024
#: The most of one URL source the box reads.
MAX_URL_BYTES = 10 * 1024 * 1024
#: Chunks per ``writeKnowledgeChunks`` call (M6's own bound is 500).
WRITE_BATCH = 500
#: Texts per embedding request.
EMBED_BATCH = 64
#: M6 refuses a vector of more dimensions than an index can take.
MAX_DIMENSION = 4_000
PROTOCOL_ENV = "OAF_PROVIDER_PROTOCOL"


class IngestionFailed(Exception):
    """The set cannot be built; ``reason`` is the set's ``reason_code``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ------------------------------------------------------------------------------- the input


class _ModelRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider_id: str = Field(min_length=1, max_length=80)
    model_name: str = Field(min_length=1, max_length=200)

    @property
    def key(self) -> str:
        return f"{self.provider_id}/{self.model_name}"


class _Source(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_id: str = Field(min_length=1, max_length=80)
    kind: Literal["text", "file", "url"]
    name: str = ""
    language: str = "simple"
    text: str | None = None
    file_id: str | None = Field(default=None, min_length=1, max_length=80)
    url: str | None = Field(default=None, min_length=1, max_length=2048)


class Ingestion(BaseModel):
    """The run's input: oaf-api's ``IngestionInput``."""

    model_config = ConfigDict(extra="ignore")

    knowledge_set_id: str = Field(min_length=1, max_length=80)
    agent_id: str = Field(min_length=1, max_length=80)
    embedding_model: _ModelRef | None = None
    sources: list[_Source] = Field(min_length=1, max_length=10_000)


# ------------------------------------------------------------------------------ embedding


class Embedder(Protocol):
    """Texts to vectors with one model, in order."""

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


@dataclass
class BrokerEmbedder:
    """The kernel's M04 adapter for ``protocol``, pointed at the run's provider route, with the
    broker token as its key."""

    protocol: str
    base_url: str
    broker_token: SecretStr
    model_name: str

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        provider = adapter_for(
            self.protocol,
            self.base_url,
            self.broker_token,
            models=[
                ModelInfo(
                    model_name=self.model_name,
                    capabilities=ModelCapabilities(embeddings=True),
                )
            ],
        )
        answer = await provider.embed(EmbedRequest(model=self.model_name, texts=list(texts)))
        return [list(v) for v in answer.vectors]


def _embedder(client: BoxClient, model: _ModelRef, env: Mapping[str, str]) -> Embedder:
    protocol = env.get(PROTOCOL_ENV, "").strip()
    base, token = client.tokens.provider_base_url, client.tokens.broker_token
    if not protocol or base is None or token is None:
        raise IngestionFailed("embedding_unavailable")
    return BrokerEmbedder(protocol, base, token, model.model_name)


async def _embed_all(embedder: Embedder, texts: Sequence[str]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH):
        batch = texts[start : start + EMBED_BATCH]
        try:
            answer = await embedder.embed(batch)
        except Exception:  # noqa: BLE001 -- any provider failure fails the set, by code only
            raise IngestionFailed("embedding_failed") from None
        if len(answer) != len(batch):
            raise IngestionFailed("embedding_failed")
        vectors.extend(answer)
    dimensions = {len(v) for v in vectors}
    if len(dimensions) != 1 or not 1 <= next(iter(dimensions)) <= MAX_DIMENSION:
        raise IngestionFailed("embedding_failed")
    return vectors


# -------------------------------------------------------------------------------- sources


async def _read_url(
    url: str, env: Mapping[str, str], broker_token: SecretStr | None, http: httpx.AsyncClient
) -> tuple[bytes, str | None]:
    """A URL source's bytes and content type, through its host's credential-free route."""
    try:
        host, path = split_url(url)
    except Failure:
        raise IngestionFailed("url_invalid") from None
    route = credential_free_route(host)
    base = env.get(route_env_name(route), "").strip().rstrip("/")
    # Chosen by the route's full name, read from its base URL: the setting's name is not
    # collision-free (``oaf_box.library.routes``).
    if not base or route_name(base) != route or broker_token is None:
        raise IngestionFailed("url_not_allowed")
    headers = {"Authorization": f"Bearer {broker_token.get_secret_value()}"}
    try:
        async with http.stream("GET", base + path, headers=headers) as response:
            if response.status_code != 200:
                raise IngestionFailed(
                    "url_redirected" if 300 <= response.status_code < 400 else "url_unavailable"
                )
            body = bytearray()
            async for part in response.aiter_bytes():
                body.extend(part)
                if len(body) > MAX_URL_BYTES:
                    raise IngestionFailed("source_too_large")
            return bytes(body), response.headers.get("content-type")
    except httpx.HTTPError:
        raise IngestionFailed("url_unavailable") from None


async def _read(
    client: BoxClient, source: _Source, env: Mapping[str, str], http: httpx.AsyncClient
) -> Parsed:
    """One source's text, and the PDF pages it had none on."""
    if source.kind == "text":
        if not source.text:
            raise IngestionFailed("no_text")
        return parse(source.text.encode("utf-8"), name=source.name)
    outside = "knowledge_file" if source.kind == "file" else "knowledge_url"
    client.events.emit("run.input.marked_untrusted", {"source": outside, "ref": source.source_id})
    if source.kind == "file":
        if source.file_id is None:
            raise IngestionFailed("input_invalid")
        try:
            data = await client.read_file(source.file_id, MAX_FILE_BYTES)
        except FileTooLarge:
            raise IngestionFailed("source_too_large") from None
        except Refused:
            raise IngestionFailed("file_unavailable") from None
        content_type = None
    else:
        if source.url is None:
            raise IngestionFailed("input_invalid")
        data, content_type = await _read_url(source.url, env, client.tokens.broker_token, http)
    return parse(data, name=source.name or source.url or "", content_type=content_type)


# ---------------------------------------------------------------------------------- the run


async def _complete(client: BoxClient, set_id: str, outcome: dict[str, Any]) -> None:
    try:
        await client.call("POST", f"/v1/knowledge-sets/{set_id}/complete", body=outcome)
    except Refused as refused:
        if refused.code != "knowledge.set_immutable":
            raise


async def ingest(
    client: BoxClient,
    *,
    env: Mapping[str, str] | None = None,
    http: httpx.AsyncClient | None = None,
    embedder: Embedder | None = None,
) -> dict[str, Any]:
    """Build the set the run's input names; the outcome sent to ``completeKnowledgeSet``."""
    env = os.environ if env is None else env
    run = await client.get_run()
    try:
        work = Ingestion.model_validate(run.get("input"))
    except ValidationError:
        # Nothing to complete: an input that names no set cannot say which set failed.
        raise IngestionFailed("input_invalid") from None
    own_http = http is None
    http = new_http_client() if http is None else http
    try:
        outcome = await _build(client, work, env, http, embedder)
    except IngestionFailed as failed:
        outcome = {"ok": False, "reason_code": failed.reason}
    except Unparseable as unparseable:
        outcome = {"ok": False, "reason_code": unparseable.reason}
    finally:
        if own_http:
            await http.aclose()
    await _complete(client, work.knowledge_set_id, outcome)
    await client.events.flush()
    return outcome


async def _build(
    client: BoxClient,
    work: Ingestion,
    env: Mapping[str, str],
    http: httpx.AsyncClient,
    embedder: Embedder | None,
) -> dict[str, Any]:
    chunks: list[dict[str, Any]] = []
    # oaf-box#32: the PDF pages a source gave no text on, so the person learns the set was built
    # without them. Named only when there are some: the outcome is otherwise what it always was.
    missing: list[dict[str, Any]] = []
    for source in work.sources:
        parsed = await _read(client, source, env, http)
        if parsed.pages_without_text:
            missing.append(
                {"source_id": source.source_id, "pages": list(parsed.pages_without_text)}
            )
        for number, body in enumerate(chunk(parsed.text)):
            chunks.append(
                {
                    "source_id": source.source_id,
                    "chunk_no": number,
                    "text": body,
                    "tokens": count_tokens(body),
                }
            )
    if not chunks:
        raise IngestionFailed("no_text")
    dimension: int | None = None
    model = work.embedding_model
    if model is not None:
        vectors = await _embed_all(
            embedder or _embedder(client, model, env), [c["text"] for c in chunks]
        )
        dimension = len(vectors[0])
        for c, vector in zip(chunks, vectors, strict=True):
            c["embedding"] = vector
            c["embedding_model"] = model.key
    for start in range(0, len(chunks), WRITE_BATCH):
        await client.call(
            "POST",
            f"/v1/knowledge-sets/{work.knowledge_set_id}/chunks",
            body={"chunks": chunks[start : start + WRITE_BATCH]},
        )
    outcome: dict[str, Any] = {
        "ok": True,
        "token_count": sum(c["tokens"] for c in chunks),
        "embedding_model": None if model is None else model.key,
        "embedding_dimension": dimension,
    }
    if missing:
        outcome["pages_without_text"] = missing
    return outcome


async def _entry(client: BoxClient) -> None:
    # Repository rule 2: the masking filter first, before anything can log.
    masking.install(client.tokens.broker_token, client.tokens.run_token)
    try:
        await ingest(client)
    except BoxStop:
        raise
    except IngestionFailed as failed:
        # Only an input that names no set reaches here; the run fails, and says why.
        print(f"oaf-box: knowledge ingestion refused its input ({failed.reason})", file=sys.stderr)
        raise SystemExit(1) from None


def main() -> int:
    """The system task's entry point."""
    from oaf_box.agent.main import run_box

    return asyncio.run(run_box(_entry))


if __name__ == "__main__":
    sys.exit(main())
