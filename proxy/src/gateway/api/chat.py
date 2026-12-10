"""Public OpenAI-compatible routes under /v1 (docs/api.md section 1, docs/design.md section 7).

Streaming: the relay waits up to KEEPALIVE_INTERVAL_S for the first upstream chunk. Errors
inside that window are real HTTP errors; after it the response has started (keep-alive
comments), so later errors become a final `data: {"error": ...}` event without `[DONE]`.
Fallback, breaker and TTFT/total timeouts arrive in Phase 6; disconnect handling in T1.7.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from gateway.api import sse
from gateway.api.errors import (
    GatewayError,
    OverloadedError,
    UpstreamError,
    UpstreamTimeoutError,
    UpstreamUnavailableError,
    error_body,
)
from gateway.api.schemas import ChatCompletionRequest
from gateway.config import Settings
from gateway.providers.base import (
    OVERLOADED_STATUS,
    ChatChunk,
    ChatResult,
    ModelProvider,
    ProviderConnectionError,
    ProviderError,
    ProviderHTTPError,
    ProviderTimeoutError,
)
from gateway.providers.models import listed_models, resolve_model

router = APIRouter(prefix="/v1")
logger = structlog.get_logger(__name__)

MODEL_OWNER = "gateway"
MODEL_CREATED = 0  # OpenAI's schema needs an int; aliases have no real creation time
KEEPALIVE_INTERVAL_S = 15.0
UPSTREAM_RETRY_AFTER_S = 5
STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class ModelCard(BaseModel):
    id: str
    object: Literal["model"] = "model"
    created: int = MODEL_CREATED
    owned_by: str = MODEL_OWNER


class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelCard]


def _settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("app settings missing: build the app with create_app()")
    return settings


def _provider(request: Request) -> ModelProvider:
    provider = getattr(request.app.state, "provider", None)
    if not isinstance(provider, ModelProvider):
        raise RuntimeError("model provider missing: the app lifespan has not started")
    return provider


def to_gateway_error(exc: ProviderError) -> GatewayError:
    """Map a provider failure to the documented HTTP error (docs/api.md section 4)."""
    if isinstance(exc, ProviderConnectionError):
        return UpstreamUnavailableError(
            "model server unavailable", retry_after_s=UPSTREAM_RETRY_AFTER_S
        )
    if isinstance(exc, ProviderTimeoutError):
        return UpstreamTimeoutError("model server timed out")
    if isinstance(exc, ProviderHTTPError) and exc.status_code == OVERLOADED_STATUS:
        return OverloadedError("model server is busy", retry_after_s=UPSTREAM_RETRY_AFTER_S)
    return UpstreamError("model server returned an invalid response")


def _completion_json(result: ChatResult, completion_id: str, model: str) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result.content},
                "finish_reason": result.finish_reason,
            }
        ],
    }
    if result.usage is not None:
        body["usage"] = {
            "prompt_tokens": result.usage.prompt_tokens,
            "completion_tokens": result.usage.completion_tokens,
            "total_tokens": result.usage.prompt_tokens + result.usage.completion_tokens,
        }
    return body


async def _relay(
    upstream: AsyncIterator[ChatChunk],
    first: "asyncio.Future[ChatChunk]",
    body: ChatCompletionRequest,
    completion_id: str,
    model: str,
    request_id: str | None,
) -> AsyncIterator[str]:
    include_usage = sse.wants_usage(body)

    def render(chunk: ChatChunk) -> str | None:
        if sse.is_usage_only(chunk) and not include_usage:
            return None
        return sse.format_event(sse.restamp(chunk, completion_id, model))

    try:
        while not first.done():
            done, _ = await asyncio.wait({first}, timeout=KEEPALIVE_INTERVAL_S)
            if not done:
                yield sse.KEEPALIVE
        try:
            chunk: ChatChunk | None = first.result()
        except StopAsyncIteration:
            chunk = None
        while chunk is not None:
            event = render(chunk)
            if event:
                yield event
            chunk = await anext(upstream, None)
        yield sse.DONE
    except ProviderError as exc:
        logger.warning("upstream_stream_error", error_class=type(exc).__name__)
        yield sse.format_event(error_body(to_gateway_error(exc), request_id))
    except Exception as exc:  # a bug mid-stream: still end with an error event, not a cut
        logger.error("stream_internal_error", error_class=type(exc).__name__)
        yield sse.format_event(error_body(GatewayError("internal error"), request_id))
    finally:
        if not first.done():
            first.cancel()
            await asyncio.wait({first})
        await _close(upstream)


def _retrieve_exception(future: "asyncio.Future[ChatChunk]") -> None:
    if not future.cancelled():
        future.exception()


async def _close(upstream: AsyncIterator[ChatChunk]) -> None:
    """Close the provider's generator so its upstream HTTP stream is released."""
    aclose = getattr(upstream, "aclose", None)
    if aclose is not None:
        await aclose()


async def _stream_response(
    provider: ModelProvider,
    body: ChatCompletionRequest,
    model: str,
    completion_id: str,
    request_id: str | None,
    headers: dict[str, str],
) -> Response:
    upstream = provider.stream_chat(body, model)
    first: asyncio.Future[ChatChunk] = asyncio.ensure_future(anext(upstream))
    # Mark the exception retrieved so asyncio never logs it (its text may hold prompt data).
    first.add_done_callback(_retrieve_exception)
    try:
        await asyncio.wait({first}, timeout=KEEPALIVE_INTERVAL_S)
    except BaseException:  # handler cancelled while waiting: release the upstream stream
        first.cancel()
        await _close(upstream)
        raise
    error = first.exception() if first.done() else None
    if error is not None and not isinstance(error, StopAsyncIteration):
        await _close(upstream)
        if isinstance(error, ProviderError):
            raise to_gateway_error(error) from error
        raise error  # a bug, not an upstream failure: the catch-all returns 500
    events = _relay(upstream, first, body, completion_id, model, request_id)
    return StreamingResponse(
        events, media_type="text/event-stream", headers={**STREAM_HEADERS, **headers}
    )


@router.get("/models")
async def list_models(request: Request) -> ModelList:
    names = listed_models(_settings(request))
    return ModelList(data=[ModelCard(id=name) for name in names])


@router.post("/chat/completions", response_model=None)
async def create_chat_completion(request: Request, body: ChatCompletionRequest) -> Response:
    route = resolve_model(body.model, _settings(request))
    provider = _provider(request)
    request_id = getattr(request.state, "request_id", None)
    completion_id = "chatcmpl-" + (request_id or str(uuid.uuid4())).replace("-", "")
    headers = {"X-Model-Used": route.primary}
    if body.stream:
        return await _stream_response(
            provider, body, route.primary, completion_id, request_id, headers
        )
    try:
        result = await provider.chat(body, route.primary)
    except ProviderError as exc:
        raise to_gateway_error(exc) from exc
    return JSONResponse(_completion_json(result, completion_id, route.primary), headers=headers)
