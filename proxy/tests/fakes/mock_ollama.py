"""Scriptable mock of Ollama's OpenAI-compatible API (docs/testing.md section 3).

Serves `POST /v1/chat/completions` (always streamed, as the gateway always streams
upstream), `POST /api/embed` and `GET /api/tags`. Each chat request follows the current
`Script`: chunks with per-chunk delays, a delay before the first token, and failure
injection. `open_streams` counts chat streams still being served, so disconnect tests can
assert it drops to 0. Runs on a real loopback socket (`MockOllama.serve()`), because
httpx's ASGITransport buffers whole responses and never delivers a disconnect.
"""

import asyncio
import hashlib
import json
import socket
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Literal

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

Failure = Literal["http_500", "overloaded_503", "malformed_json", "truncate", "drop"]

EMBED_DIM = 768  # nomic-embed-text
SERVER_START_TIMEOUT_S = 5.0
LIFESPAN_START_TIMEOUT_S = 60.0  # the gateway lifespan loads spaCy twice (PII + NER)


@dataclass(frozen=True)
class Script:
    """What the next chat requests receive.

    failure: http_500 / overloaded_503 answer with that status before streaming;
    malformed_json sends an invalid data line after `chunks`; truncate ends after `chunks`
    without `[DONE]`; drop aborts the connection after `chunks`.
    Timeout before the first token: set `first_delay_s` above the client's timeout.
    fail_models: when set, `failure` applies only to these models (the others answer
    normally), e.g. a failing primary in front of a healthy fallback.
    """

    chunks: tuple[str, ...] = ("Hel", "lo")
    first_delay_s: float = 0.0
    chunk_delay_s: float = 0.0
    failure: Failure | None = None
    finish_reason: str = "stop"
    usage: tuple[int, int] = (9, 2)
    fail_models: frozenset[str] = frozenset()

    def for_model(self, model: str) -> "Script":
        if self.fail_models and model not in self.fail_models:
            return replace(self, failure=None)
        return self


class DropConnection(Exception):
    """Raised mid-body: uvicorn then aborts the connection without finishing it."""


@dataclass
class MockOllama:
    script: Script = field(default_factory=Script)
    open_streams: int = 0
    chat_requests: list[dict[str, Any]] = field(default_factory=list)
    embed_requests: list[dict[str, Any]] = field(default_factory=list)
    # Base URL of a real Ollama: /api/embed is forwarded there unchanged (real vectors for the
    # Phase 5 exit test) while chat stays scripted. None: deterministic fake vectors.
    embed_upstream: str | None = None
    # When set, every chat stream waits for it before its first chunk: a test holds the
    # model "busy" for exactly as long as it needs, instead of relying on a delay.
    gate: asyncio.Event | None = None
    _stream_closed: asyncio.Condition = field(default_factory=asyncio.Condition)

    def app(self) -> Starlette:
        return Starlette(
            routes=[
                Route("/v1/chat/completions", self._chat, methods=["POST"]),
                Route("/api/embed", self._embed, methods=["POST"]),
                Route("/api/tags", self._tags, methods=["GET"]),
            ]
        )

    async def wait_until_no_open_streams(self, timeout_s: float) -> bool:
        """True once no chat stream is being served; False if that takes over `timeout_s`."""
        try:
            async with asyncio.timeout(timeout_s), self._stream_closed:
                await self._stream_closed.wait_for(lambda: self.open_streams == 0)
        except TimeoutError:
            return False
        return True

    async def _stream_ended(self) -> None:
        async with self._stream_closed:
            self.open_streams -= 1
            self._stream_closed.notify_all()

    def serve(self) -> "AbstractAsyncContextManager[str]":
        """Serve on 127.0.0.1 at a free port; yields the base URL."""
        return serve_app(self.app())

    async def _chat(self, request: Request) -> Response:
        payload = await request.json()
        self.chat_requests.append(payload)
        script = self.script.for_model(payload["model"])
        if script.failure == "http_500":
            return JSONResponse({"error": "internal"}, status_code=500)
        if script.failure == "overloaded_503":
            return JSONResponse({"error": "server busy"}, status_code=503)
        return _CountedStream(self, self._events(script, payload["model"]))

    async def _events(self, script: Script, model: str) -> AsyncIterator[str]:
        await asyncio.sleep(script.first_delay_s)
        if self.gate is not None:
            await self.gate.wait()
        for index, text in enumerate(script.chunks):
            if index:
                await asyncio.sleep(script.chunk_delay_s)
            last = index == len(script.chunks) - 1 and script.failure is None
            yield _data(_chunk(model, text, script.finish_reason if last else None))
        if script.failure == "malformed_json":
            yield "data: {not json\n\n"
            return
        if script.failure == "truncate":
            return
        if script.failure == "drop":
            raise DropConnection
        prompt, completion = script.usage
        yield _data(_usage_chunk(model, prompt, completion))
        yield "data: [DONE]\n\n"

    async def _embed(self, request: Request) -> Response:
        payload = await request.json()
        self.embed_requests.append(payload)
        if self.embed_upstream is not None:
            async with httpx.AsyncClient(base_url=self.embed_upstream, timeout=30) as client:
                upstream = await client.post("/api/embed", content=await request.body())
            return Response(upstream.content, upstream.status_code, media_type="application/json")
        inputs = payload["input"] if isinstance(payload["input"], list) else [payload["input"]]
        return JSONResponse(
            {"model": payload["model"], "embeddings": [embedding(text) for text in inputs]}
        )

    async def _tags(self, request: Request) -> Response:
        return JSONResponse({"models": []})


class _CountedStream(StreamingResponse):
    """Counts itself open until the response ends for any reason (done, error, disconnect)."""

    def __init__(self, mock: MockOllama, events: AsyncIterator[str]) -> None:
        super().__init__(events, media_type="text/event-stream")
        self._mock = mock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self._mock.open_streams += 1
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._mock._stream_ended()


@asynccontextmanager
async def serve_app(app: ASGIApp, *, lifespan: Literal["on", "off"] = "off") -> AsyncIterator[str]:
    """Run `app` with uvicorn on a free loopback port for the block; yields the base URL."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan=lifespan))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        start_timeout = LIFESPAN_START_TIMEOUT_S if lifespan == "on" else SERVER_START_TIMEOUT_S
        async with asyncio.timeout(start_timeout):
            while not server.started:  # noqa: ASYNC110 - uvicorn exposes no "started" event
                await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task
        sock.close()


def embedding(text: str, dim: int = EMBED_DIM) -> list[float]:
    """Deterministic unit-length vector per text (same text, same vector)."""
    seed = hashlib.sha256(text.encode()).digest()
    raw = [(seed[i % len(seed)] - 127.5) / 127.5 for i in range(dim)]
    norm = sum(x * x for x in raw) ** 0.5
    return [x / norm for x in raw]


def _chunk(model: str, text: str, finish_reason: str | None) -> dict[str, Any]:
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish_reason}],
    }


def _usage_chunk(model: str, prompt: int, completion: int) -> dict[str, Any]:
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }


def _data(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}\n\n"
