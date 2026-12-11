"""Ollama provider over its OpenAI-compatible `/v1/chat/completions` endpoint.

Upstream calls always stream with `include_usage` (docs/design.md section 1, step 10);
`chat()` accumulates that stream. Response bodies from Ollama are never copied into errors.

Two limits, both a `ProviderTimeoutError` (a breaker failure, design section 6):
`ttft_timeout_s` from the start of the call to the first data chunk (waiting for headers,
keep-alive comments and blank lines all count against it), and `total_timeout_s` for the whole
call. Each wait is bounded on its own, so the limits never cancel the consumer's task. If the
total limit has passed when the consumer comes back for the next chunk (a slow client), the
error is `ProviderConsumerStalledError`: still a timeout for the client, but not a breaker failure.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable
from contextlib import AsyncExitStack
from typing import Any, Final

import httpx
import structlog

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import (
    ChatChunk,
    ChatResult,
    ProviderConnectionError,
    ProviderConsumerStalledError,
    ProviderHTTPError,
    ProviderProtocolError,
    ProviderStreamError,
    ProviderTimeoutError,
    Usage,
)

logger = structlog.get_logger(__name__)

CHAT_PATH = "/v1/chat/completions"
HEALTH_PATH = "/api/tags"
HEALTH_TIMEOUT_S = 2.0
DEFAULT_TTFT_TIMEOUT_S = 20.0  # TTFT_TIMEOUT_S
DEFAULT_TOTAL_TIMEOUT_S = 120.0  # TOTAL_TIMEOUT_S
FORWARDED_FIELDS = ("temperature", "top_p", "max_tokens", "stop", "seed", "response_format")
DATA_PREFIX = "data:"
DONE_MARKER = "[DONE]"


def build_payload(request: ChatCompletionRequest, model: str) -> dict[str, Any]:
    """Upstream body: real model name, known fields only, always streaming with usage."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": m.role, "content": m.content} for m in request.messages],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    for field in FORWARDED_FIELDS:
        value = getattr(request, field)
        if value is not None:
            payload[field] = value
    return payload


def _parse_data_line(line: str) -> ChatChunk | None:
    """Return a chunk, None for the DONE marker; raise on malformed or error events."""
    data = line[len(DATA_PREFIX) :].strip()
    if data == DONE_MARKER:
        return None
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ProviderProtocolError("upstream sent invalid JSON in the stream") from exc
    if not isinstance(parsed, dict):
        raise ProviderProtocolError("upstream stream event is not a JSON object")
    if "error" in parsed:
        raise ProviderStreamError("upstream reported an error mid-stream")
    return parsed


JSON_HEADERS: Final = {"content-type": "application/json"}


def _ascii_json(payload: dict[str, Any]) -> bytes:
    """httpx's `json=` encodes as UTF-8, which fails on a lone surrogate (valid in a client's
    JSON as "\\ud800"); escaped ASCII JSON carries any string."""
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")


class OllamaProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        ttft_timeout_s: float = DEFAULT_TTFT_TIMEOUT_S,
        total_timeout_s: float = DEFAULT_TOTAL_TIMEOUT_S,
    ) -> None:
        self._client = client
        self.ttft_timeout_s = ttft_timeout_s
        self.total_timeout_s = total_timeout_s

    async def _within[T](self, awaitable: Awaitable[T], started: float, awaiting_first: bool) -> T:
        """Await `awaitable` within what is left of the total limit (and of the TTFT limit
        until the first chunk); expiry is a `ProviderTimeoutError`."""
        elapsed = asyncio.get_running_loop().time() - started
        total_left = self.total_timeout_s - elapsed
        ttft_left = self.ttft_timeout_s - elapsed if awaiting_first else total_left
        limit = asyncio.timeout(max(0.0, min(total_left, ttft_left)))
        try:
            async with limit:
                return await awaitable
        except TimeoutError as exc:
            if not limit.expired():  # a timeout of the awaited code itself, not our limit
                raise
            phase = "ttft" if awaiting_first and ttft_left <= total_left else "total"
            logger.warning("upstream_timeout", phase=phase)
            raise ProviderTimeoutError("upstream timed out") from exc

    async def stream_chat(
        self, request: ChatCompletionRequest, model: str
    ) -> AsyncIterator[ChatChunk]:
        payload = build_payload(request, model)
        started = asyncio.get_running_loop().time()
        try:
            async with AsyncExitStack() as stack:
                opened = stack.enter_async_context(
                    self._client.stream(
                        "POST", CHAT_PATH, content=_ascii_json(payload), headers=JSON_HEADERS
                    )
                )
                response = await self._within(opened, started, awaiting_first=True)
                if response.status_code >= 400:
                    raise ProviderHTTPError(response.status_code)
                lines = response.aiter_lines()
                awaiting_first = True
                while True:
                    if asyncio.get_running_loop().time() - started >= self.total_timeout_s:
                        # Out of time while the caller was not reading: not the model's fault.
                        logger.warning("upstream_timeout", phase="consumer_stalled")
                        raise ProviderConsumerStalledError("upstream timed out")
                    try:
                        line = await self._within(anext(lines), started, awaiting_first)
                    except StopAsyncIteration:
                        break
                    if not line.startswith(DATA_PREFIX):
                        continue  # blank separators and ": keep-alive" comments
                    parsed = _parse_data_line(line)
                    if parsed is None:
                        return
                    awaiting_first = False
                    yield parsed
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError("upstream timed out") from exc
        except httpx.TransportError as exc:
            raise ProviderConnectionError("upstream connection failed") from exc
        except httpx.HTTPError as exc:  # decoding, redirects: the response is unusable
            raise ProviderProtocolError("upstream response could not be read") from exc
        raise ProviderProtocolError("upstream stream ended before [DONE]")

    async def chat(self, request: ChatCompletionRequest, model: str) -> ChatResult:
        parts: list[str] = []
        chunk_id, upstream_model = "", model
        finish_reason: str | None = None
        usage: Usage | None = None
        async for chunk in self.stream_chat(request, model):
            chunk_id = str(chunk.get("id", chunk_id))
            upstream_model = str(chunk.get("model", upstream_model))
            for choice in chunk.get("choices") or []:
                parts.append(choice.get("delta", {}).get("content") or "")
                finish_reason = choice.get("finish_reason") or finish_reason
            if chunk.get("usage"):
                usage = Usage(
                    prompt_tokens=int(chunk["usage"].get("prompt_tokens", 0)),
                    completion_tokens=int(chunk["usage"].get("completion_tokens", 0)),
                )
        return ChatResult(chunk_id, upstream_model, "".join(parts), finish_reason, usage)

    async def health_check(self) -> bool:
        try:
            response = await self._client.get(HEALTH_PATH, timeout=HEALTH_TIMEOUT_S)
        except httpx.HTTPError:
            return False
        return response.status_code == 200
