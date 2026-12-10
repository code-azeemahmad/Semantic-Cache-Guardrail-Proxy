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
from gateway.guardrails.runner import GuardRunner, raise_if_blocked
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
from gateway.ratelimit.gate import RateLimitGate
from gateway.ratelimit.limiter import Decision
from gateway.ratelimit.tokens import actual_tokens, estimate_prompt_tokens, reserve_for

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


def _rate_gate(request: Request) -> RateLimitGate:
    gate = getattr(request.app.state, "rate_gate", None)
    if not isinstance(gate, RateLimitGate):
        raise RuntimeError("rate limiter missing: the app lifespan has not started")
    return gate


def _guards(request: Request) -> GuardRunner:
    guards = getattr(request.app.state, "guards", None)
    if guards is None:
        raise RuntimeError("guard runner missing: the app lifespan has not started")
    return guards  # type: ignore[no-any-return]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class Budget:
    """One admitted request's reservation, settled exactly once (design step 14)."""

    def __init__(self, gate: RateLimitGate, decision: Decision, prompt_estimate: int) -> None:
        self._gate = gate
        self._decision = decision
        self._prompt_estimate = prompt_estimate
        self._settled = False

    async def settle(self, actual: int) -> None:
        if self._settled:
            return
        self._settled = True
        with anyio.CancelScope(shield=True):  # a disconnect must not skip the refund
            await self._gate.settle(self._decision, actual)

    async def settle_result(self, result: ChatResult) -> None:
        try:
            actual = actual_tokens(result.usage, self._prompt_estimate, len(result.content))
        except ValueError:  # malformed upstream usage (e.g. negative): estimate instead
            actual = actual_tokens(None, self._prompt_estimate, len(result.content))
        await self.settle(actual)

    async def settle_relay(self, relay: Relay) -> None:
        """A stream whose first chunk arrived was produced, even if the client never read it."""
        produced = relay.produced or relay.first_arrived()
        await self.settle(
            actual_tokens(relay.usage, self._prompt_estimate, relay.text_chars, produced=produced)
        )

    async def settle_failure(self, exc: BaseException) -> None:
        """A failed call: a timeout means the model worked on the prompt (charge that);
        anything else (refused connection, overload, bug, cancellation) produced nothing."""
        timed_out = isinstance(exc, UpstreamTimeoutError)
        await self.settle(self._prompt_estimate if timed_out else 0)

    async def settle_cancelled(self) -> None:
        """The client left during the call: the model read the prompt; charge that."""
        await self.settle(self._prompt_estimate)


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
    budget: Budget,
) -> Response:
    handed_over = False
    try:
        relay = Relay(provider.stream_chat(body, model), to_gateway_error)
        watcher = watch_disconnect(request.receive)
        try:
            client_gone = await relay.wait_first(KEEPALIVE_INTERVAL_S, watcher)
        finally:
            watcher.cancel()
        if client_gone:
            await relay.release()
            await budget.settle_cancelled()
            return _client_closed()
        error = relay.early_error()
        if error is not None:
            await relay.release()
            if isinstance(error, ProviderError):
                raise to_gateway_error(error) from error
            raise error  # a bug, not an upstream failure: the catch-all returns 500
        events = relay.events(body, completion_id, model, request_id, KEEPALIVE_INTERVAL_S)
        response = RelayResponse(relay, events, headers, on_finish=budget.settle_relay)
        handed_over = True  # from here the response settles when the stream ends
        return response
    finally:
        if not handed_over:
            await budget.settle(0)  # nothing reached the client (no-op if already settled)


@router.get("/models")
async def list_models(request: Request) -> ModelList:
    names = listed_models(_settings(request))
    return ModelList(data=[ModelCard(id=name) for name in names])


@router.post("/chat/completions", response_model=None)
async def create_chat_completion(request: Request, body: ChatCompletionRequest) -> Response:
    route = resolve_model(body.model, _settings(request))  # invalid requests take no tokens
    provider = _provider(request)
    principal = request.state.principal  # set by require_principal: the only tenant source
    gate = _rate_gate(request)
    decision = await gate.admit(
        principal.tenant_id, principal.policy, now_ms=_now_ms(), reserve=reserve_for(body)
    )  # 429 here: the model is never called
    budget = Budget(gate, decision, estimate_prompt_tokens(body))
    try:  # design step 5: policy and tenant only from the authenticated key, never the body
        outcome = await _guards(request).run(
            body, principal.policy, tenant=str(principal.tenant_id)
        )
        raise_if_blocked(outcome)
    except BaseException:
        await budget.settle(0)  # refused (or gone) before the model saw anything
        raise
    # Eligibility (Phase 4) reads the flags. It holds raw text (messages unless redacted):
    # never log, serialize or persist it.
    request.state.guard_outcome = outcome
    outgoing = body.model_copy(update={"messages": list(outcome.messages)})  # redacted
    request_id = getattr(request.state, "request_id", None)
    completion_id = "chatcmpl-" + (request_id or str(uuid.uuid4())).replace("-", "")
    headers = {"X-Model-Used": route.primary, "X-RateLimit-Remaining": str(decision.remaining)}
    if outcome.header is not None:
        headers["X-Guardrail"] = outcome.header
        # "/" not ",": the log filter's SAFE_VALUE allows no commas
        logger.info("guardrail_applied", guardrail="/".join(outcome.labels))
    if body.stream:
        return await _stream_response(
            request, provider, outgoing, route.primary, completion_id, request_id, headers, budget
        )
    try:
        result = await _complete(request, provider, outgoing, route.primary)
    except BaseException as exc:
        await budget.settle_failure(exc)
        raise
    if result is None:
        await budget.settle_cancelled()
        return _client_closed()
    await budget.settle_result(result)
    return JSONResponse(_completion_json(result, completion_id, route.primary), headers=headers)
