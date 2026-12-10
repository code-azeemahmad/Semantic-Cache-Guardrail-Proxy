"""Ollama provider over its OpenAI-compatible `/v1/chat/completions` endpoint.

Upstream calls always stream with `include_usage` (docs/design.md section 1, step 10);
`chat()` accumulates that stream. Response bodies from Ollama are never copied into errors.
"""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import (
    ChatChunk,
    ChatResult,
    ProviderConnectionError,
    ProviderHTTPError,
    ProviderProtocolError,
    ProviderStreamError,
    ProviderTimeoutError,
    Usage,
)

CHAT_PATH = "/v1/chat/completions"
HEALTH_PATH = "/api/tags"
HEALTH_TIMEOUT_S = 2.0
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


class OllamaProvider:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def stream_chat(
        self, request: ChatCompletionRequest, model: str
    ) -> AsyncIterator[ChatChunk]:
        payload = build_payload(request, model)
        try:
            async with self._client.stream("POST", CHAT_PATH, json=payload) as response:
                if response.status_code >= 400:
                    raise ProviderHTTPError(response.status_code)
                async for line in response.aiter_lines():
                    if not line.startswith(DATA_PREFIX):
                        continue  # blank separators and ": keep-alive" comments
                    parsed = _parse_data_line(line)
                    if parsed is None:
                        return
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
