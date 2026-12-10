"""Public OpenAI-compatible routes under /v1 (docs/api.md section 1, docs/design.md section 7).

Streaming: the relay waits up to KEEPALIVE_INTERVAL_S for the first upstream chunk. Errors
inside that window are real HTTP errors; after it the response has started (keep-alive
comments), so later errors become a final `data: {"error": ...}` event without `[DONE]`.
Lifecycle and disconnect handling live in `api/relay.py`. Fallback, breaker and TTFT/total
timeouts arrive in Phase 6.
"""

import asyncio
import time
import uuid
from typing import Any, Literal

import anyio
import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from gateway.api.auth import require_principal
from gateway.api.errors import (
    GatewayError,
    OverloadedError,
    UpstreamError,
    UpstreamTimeoutError,
    UpstreamUnavailableError,
)
from gateway.api.relay import (
    CLIENT_CLOSED_REQUEST,
    Relay,
    RelayResponse,
    client_gone,
    retrieve_exception,
    watch_disconnect,
)
from gateway.api.schemas import ChatCompletionRequest
from gateway.config import Settings
from gateway.providers.base import (
    OVERLOADED_STATUS,
    ChatResult,
    ModelProvider,
    ProviderConnectionError,
    ProviderError,
    ProviderHTTPError,
    ProviderTimeoutError,
)
from gateway.providers.models import listed_models, resolve_model

# Every /v1 route needs a valid client key (401 otherwise).
router = APIRouter(prefix="/v1", dependencies=[Depends(require_principal)])
logger = structlog.get_logger(__name__)

MODEL_OWNER = "gateway"
MODEL_CREATED = 0  # OpenAI's schema needs an int; aliases have no real creation time
KEEPALIVE_INTERVAL_S = 15.0
UPSTREAM_RETRY_AFTER_S = 5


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
        return UpstreamUnavailableError(retry_after_s=UPSTREAM_RETRY_AFTER_S)
    if isinstance(exc, ProviderTimeoutError):
        return UpstreamTimeoutError()
    if isinstance(exc, ProviderHTTPError) and exc.status_code == OVERLOADED_STATUS:
        return OverloadedError(retry_after_s=UPSTREAM_RETRY_AFTER_S)
    return UpstreamError()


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


def _client_closed() -> Response:
    """Nobody is listening any more: uvicorn drops this response and logs no access line."""
    logger.info("client_disconnected", status=CLIENT_CLOSED_REQUEST)
    return Response(status_code=CLIENT_CLOSED_REQUEST)


async def _complete(
    request: Request, provider: ModelProvider, body: ChatCompletionRequest, model: str
) -> ChatResult | None:
    """Non-stream call to the provider, cancelled if the client disconnects (None then)."""
    watcher = watch_disconnect(request.receive)
    call = asyncio.ensure_future(provider.chat(body, model))
    call.add_done_callback(retrieve_exception)
    try:
        pending: set[asyncio.Future[Any]] = {call, watcher}
        await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        if not call.done() and not client_gone(watcher):  # watch ended without a disconnect
            await asyncio.wait({call})
    finally:
        watcher.cancel()
        if not call.done():
            call.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.wait({call})
    if call.cancelled():
        return None
    try:
        return call.result()
    except ProviderError as exc:
        raise to_gateway_error(exc) from exc


async def _stream_response(
    request: Request,
    provider: ModelProvider,
    body: ChatCompletionRequest,
    model: str,
    completion_id: str,
    request_id: str | None,
    headers: dict[str, str],
) -> Response:
    relay = Relay(provider.stream_chat(body, model), to_gateway_error)
    watcher = watch_disconnect(request.receive)
    try:
        client_gone = await relay.wait_first(KEEPALIVE_INTERVAL_S, watcher)
    finally:
        watcher.cancel()
    if client_gone:
        await relay.release()
        return _client_closed()
    error = relay.early_error()
    if error is not None:
        await relay.release()
        if isinstance(error, ProviderError):
            raise to_gateway_error(error) from error
        raise error  # a bug, not an upstream failure: the catch-all returns 500
    events = relay.events(body, completion_id, model, request_id, KEEPALIVE_INTERVAL_S)
    return RelayResponse(relay, events, headers)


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
            request, provider, body, route.primary, completion_id, request_id, headers
        )
    result = await _complete(request, provider, body, route.primary)
    if result is None:
        return _client_closed()
    return JSONResponse(_completion_json(result, completion_id, route.primary), headers=headers)
