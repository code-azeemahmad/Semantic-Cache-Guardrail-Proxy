"""Calling the model and settling the budget (docs/design.md steps 11 and 14).

Streaming: the relay waits up to KEEPALIVE_INTERVAL_S for the first upstream chunk. Errors
inside that window are real HTTP errors; after it the response has started (keep-alive
comments), so later errors become a final `data: {"error": ...}` event without `[DONE]`.
Lifecycle and disconnect handling live in `api/relay.py`. Step order lives in
`pipeline/orchestrator.py`; the model choice (breaker, fallback) lives in `providers/router.py`;
TTFT/total timeouts arrive with T6.4.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import structlog
from fastapi import Request
from fastapi.responses import Response

from gateway.api.app_state import facts as app_state_facts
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
from gateway.db.request_row import RequestFacts, to_ms
from gateway.metrics import prom
from gateway.providers.base import (
    OVERLOADED_STATUS,
    BreakerOpenError,
    ChatResult,
    ProviderConnectionError,
    ProviderError,
    ProviderHTTPError,
    ProviderTimeoutError,
)
from gateway.providers.concurrency import AdmissionLimiter, Slot
from gateway.providers.models import ModelRoute
from gateway.providers.router import ModelRouter, RoutedResult, retry_after_seconds
from gateway.ratelimit.gate import RateLimitGate
from gateway.ratelimit.limiter import Decision
from gateway.ratelimit.tokens import token_split

logger = structlog.get_logger(__name__)

KEEPALIVE_INTERVAL_S = 15.0
UPSTREAM_RETRY_AFTER_S = 5


class Budget:
    """One admitted request's reservation, settled exactly once (design step 14)."""

    def __init__(
        self,
        gate: RateLimitGate,
        decision: Decision,
        prompt_estimate: int,
        facts: RequestFacts | None = None,
    ) -> None:
        self._gate = gate
        self._decision = decision
        self._prompt_estimate = prompt_estimate
        self._facts = facts  # the request log's tokens_in / tokens_out, set once
        self._settled = False

    async def settle(self, actual: int) -> None:
        """An amount with no split known (0, or the prompt estimate): logged as tokens in."""
        await self.settle_tokens(actual, 0)

    async def settle_tokens(self, tokens_in: int, tokens_out: int) -> None:
        if self._settled:
            return
        self._settled = True
        if self._facts is not None:
            self._facts.tokens_in, self._facts.tokens_out = tokens_in, tokens_out
        with anyio.CancelScope(shield=True):  # a disconnect must not skip the refund
            await self._gate.settle(self._decision, tokens_in + tokens_out)

    async def settle_result(self, result: ChatResult) -> None:
        try:
            split = token_split(result.usage, self._prompt_estimate, len(result.content))
        except ValueError:  # malformed upstream usage (e.g. negative): estimate instead
            split = token_split(None, self._prompt_estimate, len(result.content))
        await self.settle_tokens(*split)

    async def settle_relay(self, relay: Relay) -> None:
        """A stream whose first chunk arrived was produced, even if the client never read it."""
        produced = relay.produced or relay.first_arrived()
        await self.settle_tokens(
            *token_split(relay.usage, self._prompt_estimate, relay.text_chars, produced=produced)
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
    if isinstance(exc, BreakerOpenError):
        return UpstreamUnavailableError(retry_after_s=retry_after_seconds(exc))
    if isinstance(exc, ProviderConnectionError):
        return UpstreamUnavailableError(retry_after_s=UPSTREAM_RETRY_AFTER_S)
    if isinstance(exc, ProviderTimeoutError):
        return UpstreamTimeoutError()
    if isinstance(exc, ProviderHTTPError) and exc.status_code == OVERLOADED_STATUS:
        return OverloadedError(retry_after_s=UPSTREAM_RETRY_AFTER_S)
    return UpstreamError()


def completion_json(result: ChatResult, completion_id: str, model: str) -> dict[str, Any]:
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


def client_closed() -> Response:
    """Nobody is listening any more: uvicorn drops this response and logs no access line."""
    logger.info("client_disconnected", status=CLIENT_CLOSED_REQUEST)
    return Response(status_code=CLIENT_CLOSED_REQUEST)


def _give_back(waiting: "asyncio.Future[Slot]") -> None:
    if waiting.done() and not waiting.cancelled() and waiting.exception() is None:
        waiting.result().release()


async def admit_slot(request: Request, limiter: AdmissionLimiter) -> Slot | None:
    """Wait for a model slot (design step 9). 503 `overloaded` if the queue is full or the wait
    runs out; None if the client left while queued (it never holds a slot then). A client that
    is gone the moment a slot is free keeps it: the call's own disconnect handling cancels it."""
    queued_at = time.perf_counter()
    watcher = watch_disconnect(request.receive)
    waiting = asyncio.ensure_future(limiter.acquire())
    waiting.add_done_callback(retrieve_exception)
    try:
        try:
            pending: set[asyncio.Future[Any]] = {waiting, watcher}
            await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if not waiting.done() and not client_gone(watcher):  # watch ended, no disconnect
                await asyncio.wait({waiting})
        finally:
            watcher.cancel()
            if not waiting.done():
                waiting.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.wait({waiting})
        app_state_facts(request).queue_wait_ms = to_ms(time.perf_counter() - queued_at)
    except BaseException:
        _give_back(waiting)  # cancelled just as a slot was handed over: do not keep it
        raise
    if waiting.cancelled():
        return None
    return waiting.result()  # raises OverloadedError when shed; a slot won at once is kept


async def until_gone[T](request: Request, work: Awaitable[T]) -> T | None:
    """Await `work`, cancelled if the client disconnects first (None then; the caller answers
    `client_closed()`). Errors of `work` propagate."""
    watcher = watch_disconnect(request.receive)
    task = asyncio.ensure_future(work)
    task.add_done_callback(retrieve_exception)
    try:
        pending: set[asyncio.Future[Any]] = {task, watcher}
        await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        if not task.done() and not client_gone(watcher):  # the watch ended, no disconnect
            await asyncio.wait({task})
    finally:
        watcher.cancel()
        if not task.done():
            task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.wait({task})
    return None if task.cancelled() else task.result()


async def complete(
    request: Request, router: ModelRouter, body: ChatCompletionRequest, route: ModelRoute
) -> RoutedResult | None:
    """Non-stream call through the router, cancelled if the client disconnects (None then)."""
    watcher = watch_disconnect(request.receive)
    call = asyncio.ensure_future(router.chat(body, route))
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


def _record_stream(relay: Relay, model: str) -> None:
    """TTFT once a first chunk arrived; throughput only for a stream that ended normally with
    reported usage (completion tokens over the time after the first chunk)."""
    if relay.first_at is None:
        return
    tokens = relay.usage.completion_tokens if relay.completed and relay.usage else None
    generation_s = relay.ended_at - relay.first_at if relay.ended_at is not None else 0.0
    prom.record_stream(
        model=model,
        ttft_s=relay.first_at - relay.started_at,
        completion_tokens=tokens,
        generation_s=generation_s,
    )


async def stream_response(
    request: Request,
    router: ModelRouter,
    body: ChatCompletionRequest,
    route: ModelRoute,
    completion_id: str,
    request_id: str | None,
    headers: dict[str, str],
    budget: Budget,
    slot: Slot,
    on_complete: Callable[[Relay], Awaitable[None]] | None = None,
) -> Response:
    """Stream the upstream answer. After the response ends (any way), the budget settles,
    then `on_complete` runs (e.g. the cache write, which checks `relay.completed`), unless the
    fallback model answered: that answer is never cached. `X-Model-Used` and the chunks'
    `model` name the model that is answering."""
    stream = router.stream(body, route)

    async def finish(relay: Relay) -> None:
        slot.release()  # the model is free once the stream is over, however it ended; the
        # budget and the cache write below (Redis, Qdrant, embeddings) must not hold the queue
        await budget.settle_relay(relay)
        try:
            facts = app_state_facts(request)
            facts.model_used = stream.model
            if relay.first_at is not None:
                facts.ttft_ms = to_ms(relay.first_at - relay.started_at)
            _record_stream(relay, stream.model)
        except Exception as exc:  # facts and metrics must never skip the cache write below
            logger.error("request_record_failed", error_class=type(exc).__name__)
        if stream.fallback:
            logger.info("cache_write_skipped", outcome="fallback_model")
        elif on_complete is not None:
            await on_complete(relay)

    handed_over = False
    try:
        relay = Relay(stream, to_gateway_error)
        watcher = watch_disconnect(request.receive)
        try:
            client_gone = await relay.wait_first(KEEPALIVE_INTERVAL_S, watcher)
        finally:
            watcher.cancel()
        if client_gone:
            await relay.release()
            await budget.settle_cancelled()
            return client_closed()
        error = relay.early_error()
        if error is not None:
            await relay.release()
            if isinstance(error, ProviderError):
                raise to_gateway_error(error) from error
            raise error  # a bug, not an upstream failure: the catch-all returns 500
        events = relay.events(
            body, completion_id, lambda: stream.model, request_id, KEEPALIVE_INTERVAL_S
        )
        used = {**headers, "X-Model-Used": stream.model}
        response = RelayResponse(relay, events, used, on_finish=finish)
        handed_over = True  # from here the response settles when the stream ends
        return response
    finally:
        if not handed_over:
            slot.release()
            await budget.settle(0)  # nothing reached the client (no-op if already settled)
