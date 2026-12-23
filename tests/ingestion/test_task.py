# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The ``knowledge_ingestion`` system task against a public API and a broker in memory.

``World`` serves exactly what the task reaches, over one ``httpx.MockTransport``, and records every
request it was sent (method, URL, ``Authorization``):

* the **API relay**: ``getRun`` (the run's input, oaf-api's ``IngestionInput``), the run's events
  (read and appended), M18's ``createDownloadLink`` and the signed download, and M6's
  ``writeKnowledgeChunks`` and ``completeKnowledgeSet``, each requiring the run token;
* the **broker**: a credential-free route per allowed host (``/c/free.<host>``) and the run's
  provider route (``/c/embed``, OpenAI-shaped ``/embeddings``), each requiring the broker token.

Any other host answers a connection error, as it would in a box with no route out. Every token
here is planted; none is a credential.
"""

import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from oaf_kernel.contracts.m06_agents import IngestionOutcome
from pydantic import SecretStr

from oaf_box.agent.client import BoxClient
from oaf_box.agent.tokens import BoxTokens
from oaf_box.ingestion import task
from oaf_box.ingestion.task import ingest

SAMPLES = Path(__file__).parent / "samples"
RELAY = "http://relay.box.invalid:8081"
BROKER = "http://broker.box.invalid:8080"
RUN_TOKEN = "planted-run-token"
BROKER_TOKEN = "planted-broker-token"
RUN_ID = "run_" + "1" * 32
SET_ID = "kset_" + "2" * 32
AGENT_ID = "agt_" + "3" * 32
FILE_ID = "fil_" + "4" * 32
PROVIDER = "prv_" + "5" * 32
DIMENSION = 3


@dataclass
class World:
    input: dict[str, Any]
    files: dict[str, bytes] = field(default_factory=dict)
    pages: dict[str, tuple[int, str, bytes]] = field(default_factory=dict)  # host+path -> answer
    requests: list[tuple[str, str, str | None]] = field(default_factory=list)
    chunks: list[dict[str, Any]] = field(default_factory=list)
    completed: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    embedded: list[list[str]] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        auth = request.headers.get("authorization")
        self.requests.append((request.method, str(request.url), auth))
        origin = f"{url.scheme}://{url.netloc}"
        if origin == RELAY:
            return self._relay(request, url.path, auth)
        if origin == BROKER:
            return self._broker(request, url.path, url.query, auth)
        raise httpx.ConnectError("no route to this host from a box", request=request)

    def _relay(self, request: httpx.Request, path: str, auth: str | None) -> httpx.Response:
        if path.startswith(f"/v1/files/{FILE_ID}/content"):
            if auth is not None or "sig=" not in str(request.url):
                return _error(400, "file.link_invalid")
            return httpx.Response(200, content=self.files[FILE_ID])
        if auth != f"Bearer {RUN_TOKEN}":
            return _error(401, "auth.unauthenticated")
        body = json.loads(request.content) if request.content else None
        if path == f"/v1/runs/{RUN_ID}" and request.method == "GET":
            return httpx.Response(200, json={"id": RUN_ID, "input": self.input})
        if path == f"/v1/runs/{RUN_ID}/events" and request.method == "GET":
            return httpx.Response(200, json={"items": [], "reset": False})
        if path == f"/v1/runs/{RUN_ID}/events" and request.method == "POST":
            self.events.extend(body["events"])
            items = [{"id": f"evt_{len(self.events)}_{n}"} for n in range(len(body["events"]))]
            return httpx.Response(200, json={"items": items})
        if path.startswith("/v1/files/") and path.endswith("/download-link"):
            file_id = path.split("/")[3]
            if file_id not in self.files:
                return _error(404, "file.not_found")
            link = f"https://public.example.invalid/v1/files/{file_id}/content?link=l&sig=g"
            return httpx.Response(200, json={"url": link})
        if path == f"/v1/knowledge-sets/{SET_ID}/chunks" and request.method == "POST":
            if self.completed:
                return _error(409, "knowledge.set_immutable")
            self.chunks.extend(body["chunks"])
            return httpx.Response(204)
        if path == f"/v1/knowledge-sets/{SET_ID}/complete" and request.method == "POST":
            if self.completed:
                return _error(409, "knowledge.set_immutable")
            self.completed.append(body)
            return httpx.Response(200, json={"id": SET_ID})
        return _error(404, "request.not_found")

    def _broker(
        self, request: httpx.Request, path: str, query: str, auth: str | None
    ) -> httpx.Response:
        if auth != f"Bearer {BROKER_TOKEN}":
            return _error(401, "broker.unauthenticated")
        route, _, rest = path.removeprefix("/c/").partition("/")
        if route == "embed" and rest == "embeddings":
            texts = json.loads(request.content)["input"]
            self.embedded.append(texts)
            data = [
                {"index": i, "embedding": [float(len(t)), 1.0, 0.5]} for i, t in enumerate(texts)
            ]
            return httpx.Response(
                200, json={"data": data, "model": "embed-3", "usage": {"prompt_tokens": 7}}
            )
        if route.startswith("free."):
            key = route.removeprefix("free.") + "/" + rest + (f"?{query}" if query else "")
            if key in self.pages:
                status, content_type, content = self.pages[key]
                return httpx.Response(
                    status, content=content, headers={"content-type": content_type}
                )
            return httpx.Response(404, content=b"not here")
        return _error(403, "broker.destination_not_bound")


def _error(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": code}})


def _source(kind: str, n: int, **fields: Any) -> dict[str, Any]:
    return {
        "source_id": "ksrc_" + str(n) * 32,
        "kind": kind,
        "name": fields.pop("name", f"source {n}"),
        "language": "simple",
        "text": None,
        "file_id": None,
        "url": None,
        **fields,
    }


def _input(*sources: dict[str, Any], model: bool = False) -> dict[str, Any]:
    return {
        "knowledge_set_id": SET_ID,
        "agent_id": AGENT_ID,
        "embedding_model": {"provider_id": PROVIDER, "model_name": "embed-3"} if model else None,
        "sources": list(sources),
    }


def _client(world: World) -> tuple[BoxClient, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handle), follow_redirects=False)
    tokens = BoxTokens(
        run_id=RUN_ID,
        fencing=1,
        run_token=SecretStr(RUN_TOKEN),
        api_url=RELAY,
        broker_url=BROKER,
        broker_token=SecretStr(BROKER_TOKEN),
        provider_base_url=f"{BROKER}/c/embed",
    )
    return BoxClient(tokens, http), http


ENV = {
    "OAF_ROUTE_FREE_DOCS_EXAMPLE_COM": f"{BROKER}/c/free.docs.example.com",
    "OAF_PROVIDER_PROTOCOL": "openai_chat",
}


@pytest.fixture(autouse=True)
def _provider_through_the_world(monkeypatch: pytest.MonkeyPatch) -> None:
    """The kernel's OpenAI adapter builds its own client on ``httpx2`` (the SDK's library); here
    that client's transport is the world's, so the embedding request is the real adapter's,
    sent to the provider route like any other."""
    import httpx2
    from oaf_kernel.providers import openai_chat

    def client(**options: Any) -> Any:
        def handle(request: Any) -> Any:
            plain = httpx.Request(
                request.method,
                str(request.url),
                headers=dict(request.headers),
                content=request.content,
            )
            answer = _WORLD[0].handle(plain)
            return httpx2.Response(
                answer.status_code, headers=dict(answer.headers), content=answer.content
            )

        return httpx2.AsyncClient(transport=httpx2.MockTransport(handle), **options)

    monkeypatch.setattr(openai_chat, "transport", lambda: SimpleNamespace(AsyncClient=client))


_WORLD: list[World] = []


async def _run(world: World, env: dict[str, str] | None = None) -> dict[str, Any]:
    _WORLD[:] = [world]
    client, http = _client(world)
    try:
        return await ingest(client, env=ENV if env is None else env, http=http)
    finally:
        await client.events.aclose()
        await http.aclose()


# --- the tests the issue names ------------------------------------------------------------------


async def test_set_completed_with_token_count_and_embedding_model() -> None:
    """A text source and a file source, embedded with the tenant's model through the run's
    provider route: every chunk is written with its vector and model, and the set is completed
    with the chunks' token count and the model and dimension."""
    world = World(
        _input(
            _source("text", 6, text="Our support line is open on weekdays."),
            _source("file", 7, file_id=FILE_ID, name="policy.pdf"),
            model=True,
        ),
        files={FILE_ID: (SAMPLES / "policy.pdf").read_bytes()},
    )
    outcome = await _run(world)
    assert [c["source_id"] for c in world.chunks] == ["ksrc_" + "6" * 32, "ksrc_" + "7" * 32]
    assert all(c["chunk_no"] == 0 for c in world.chunks)
    assert "thirty days from delivery" in world.chunks[1]["text"]
    assert all(len(c["embedding"]) == DIMENSION for c in world.chunks)
    assert {c["embedding_model"] for c in world.chunks} == {f"{PROVIDER}/embed-3"}
    total = sum(c["tokens"] for c in world.chunks)
    assert total > 0
    assert world.completed == [
        {
            "ok": True,
            "token_count": total,
            "embedding_model": f"{PROVIDER}/embed-3",
            "embedding_dimension": DIMENSION,
        }
    ]
    assert outcome == world.completed[0]
    # One embedding request with every chunk's text, through the provider route.
    assert world.embedded == [[c["text"] for c in world.chunks]]


async def test_a_set_with_no_embedding_model_is_completed_text_only() -> None:
    world = World(_input(_source("text", 6, text="Plain text, no vectors.")))
    await _run(world, env={})
    assert "embedding" not in world.chunks[0]
    assert world.completed[0]["embedding_model"] is None
    assert world.completed[0]["embedding_dimension"] is None
    assert not any(url.startswith(BROKER) for _, url, _ in world.requests)


async def test_url_source_is_fetched_only_through_a_broker_route() -> None:
    """A URL source is read through the credential-free route of its host, with the broker token,
    and the source's own host is never contacted. A URL whose host the run has no route for
    fails the set, and nothing is sent anywhere but the relay."""
    world = World(
        _input(_source("url", 8, url="https://docs.example.com/help/faq?lang=en")),
        pages={
            "docs.example.com/help/faq?lang=en": (
                200,
                "text/html; charset=utf-8",
                (SAMPLES / "faq.html").read_bytes(),
            )
        },
    )
    await _run(world)
    outside = [(url, auth) for _, url, auth in world.requests if not url.startswith(RELAY)]
    assert outside == [
        (f"{BROKER}/c/free.docs.example.com/help/faq?lang=en", f"Bearer {BROKER_TOKEN}")
    ]
    assert not any("//docs.example.com" in url for _, url, _ in world.requests)
    assert "Orders ship within two working days." in world.chunks[0]["text"]
    assert world.completed[0]["ok"] is True

    elsewhere = World(_input(_source("url", 8, url="https://intranet.corp.example/secret")))
    await _run(elsewhere)
    assert elsewhere.completed == [{"ok": False, "reason_code": "url_not_allowed"}]
    assert elsewhere.chunks == []
    assert all(url.startswith(RELAY) for _, url, _ in elsewhere.requests)


async def test_a_route_is_chosen_by_its_full_name_and_a_redirect_is_not_followed() -> None:
    """Two hosts that share an ``OAF_ROUTE_`` setting name: the route whose base URL names
    another host is not used. And a redirect from the route is an answer, never followed."""
    lookalike = World(_input(_source("url", 8, url="https://docs-example.com/x")))
    env = {"OAF_ROUTE_FREE_DOCS_EXAMPLE_COM": f"{BROKER}/c/free.docs.example.com"}
    await _run(lookalike, env=env)
    assert lookalike.completed == [{"ok": False, "reason_code": "url_not_allowed"}]
    moved = World(
        _input(_source("url", 8, url="https://docs.example.com/old")),
        pages={"docs.example.com/old": (302, "text/html", b"")},
    )
    await _run(moved)
    assert moved.completed == [{"ok": False, "reason_code": "url_redirected"}]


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


async def test_the_pages_a_pdf_gave_no_text_on_are_named_in_the_outcome() -> None:
    """oaf-box#32: a PDF whose second and fourth pages are blank (a scanned page reads the same to
    the extractor) is built from its typed pages, and the outcome names pages 2 and 4 of that
    source, in the shape ``completeKnowledgeSet`` takes. A text source names none."""
    world = World(
        _input(
            _source("text", 6, text="Our support line is open on weekdays."),
            _source("file", 7, file_id=FILE_ID, name="scan.pdf"),
        ),
        files={FILE_ID: _pdf_of(["text", "blank", "text", "blank"])},
    )
    outcome = await _run(world)
    assert outcome["ok"] is True
    assert outcome["pages_without_text"] == [{"source_id": "ksrc_" + "7" * 32, "pages": [2, 4]}]
    assert world.completed == [outcome]
    assert "thirty days from delivery" in " ".join(c["text"] for c in world.chunks)
    # The kernel's own model of the outcome, as the API validates it.
    sent = IngestionOutcome.model_validate(outcome)
    assert [(p.source_id, p.pages) for p in sent.pages_without_text] == [
        ("ksrc_" + "7" * 32, (2, 4))
    ]


async def test_an_outcome_with_every_page_read_names_no_pages() -> None:
    world = World(
        _input(_source("file", 7, file_id=FILE_ID, name="typed.pdf")),
        files={FILE_ID: _pdf_of(["text", "text"])},
    )
    outcome = await _run(world)
    assert outcome["ok"] is True
    assert "pages_without_text" not in outcome
    assert IngestionOutcome.model_validate(outcome).pages_without_text == ()


async def test_unparseable_file_fails_set_with_reason() -> None:
    world = World(
        _input(
            _source("text", 6, text="Fine on its own."),
            _source("file", 7, file_id=FILE_ID, name="broken.pdf"),
        ),
        files={FILE_ID: b"%PDF-1.4\nnot a PDF at all"},
    )
    outcome = await _run(world)
    assert outcome == {"ok": False, "reason_code": "pdf_unreadable"}
    assert world.completed == [outcome]
    assert world.chunks == []  # nothing of a set that failed is written


async def test_file_and_url_sources_reported_untrusted() -> None:
    world = World(
        _input(
            _source("text", 6, text="Typed by the builder."),
            _source("file", 7, file_id=FILE_ID, name="returns.docx"),
            _source("url", 8, url="https://docs.example.com/faq"),
        ),
        files={FILE_ID: (SAMPLES / "returns.docx").read_bytes()},
        pages={"docs.example.com/faq": (200, "text/html", (SAMPLES / "faq.html").read_bytes())},
    )
    await _run(world)
    marked = [e["payload"] for e in world.events if e["type"] == "run.input.marked_untrusted"]
    assert marked == [
        {"source": "knowledge_file", "ref": "ksrc_" + "7" * 32},
        {"source": "knowledge_url", "ref": "ksrc_" + "8" * 32},
    ]
    assert world.completed[0]["ok"] is True


# --- the edges ----------------------------------------------------------------------------------


async def test_no_token_reaches_the_wrong_side() -> None:
    """The run token goes to the relay only, the broker token to the broker only, and the
    signed download carries neither."""
    world = World(
        _input(
            _source("file", 7, file_id=FILE_ID, name="stores.csv"),
            _source("url", 8, url="https://docs.example.com/faq"),
            model=True,
        ),
        files={FILE_ID: (SAMPLES / "stores.csv").read_bytes()},
        pages={"docs.example.com/faq": (200, "text/plain", b"Plain page.")},
    )
    await _run(world)
    for _, url, auth in world.requests:
        if "/content?" in url:
            assert auth is None
        elif url.startswith(RELAY):
            assert auth == f"Bearer {RUN_TOKEN}"
        else:
            assert url.startswith(BROKER) and auth == f"Bearer {BROKER_TOKEN}"
    assert world.completed[0]["ok"] is True


async def test_an_embedding_model_with_no_protocol_fails_the_set() -> None:
    """The box does not guess the provider's wire protocol: without ``OAF_PROVIDER_PROTOCOL``
    nothing is sent to the provider route and the set fails."""
    world = World(_input(_source("text", 6, text="Needs vectors."), model=True))
    await _run(world, env={})
    assert world.completed == [{"ok": False, "reason_code": "embedding_unavailable"}]
    assert not any(url.startswith(BROKER) for _, url, _ in world.requests)


async def test_a_file_the_run_may_not_read_fails_the_set() -> None:
    world = World(_input(_source("file", 7, file_id="fil_" + "9" * 32)))
    await _run(world)
    assert world.completed == [{"ok": False, "reason_code": "file_unavailable"}]


async def test_chunks_are_written_in_batches_the_api_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task, "WRITE_BATCH", 2)
    long_text = "\n\n".join(" ".join(f"w{p}x{w}" for w in range(120)) for p in range(12))
    world = World(_input(_source("text", 6, text=long_text)))
    await _run(world, env={})
    writes = [u for m, u, _ in world.requests if m == "POST" and u.endswith("/chunks")]
    assert len(world.chunks) > 2 and len(writes) == -(-len(world.chunks) // 2)
    assert [c["chunk_no"] for c in world.chunks] == list(range(len(world.chunks)))


def test_the_entry_point_is_the_module() -> None:
    assert callable(task.main)
    source = Path(task.__file__).read_text()
    assert 'if __name__ == "__main__":' in source
