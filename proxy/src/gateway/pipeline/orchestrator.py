"""The request pipeline for POST /v1/chat/completions (docs/design.md section 1).

The only module that knows step order. Steps 2-3 (authentication, tenant state) run before
it as the /v1 router dependency, which leaves the `Principal` on `request.state`: the only
source of tenant, cache namespace and policy. Then: model → rate limit → input guardrails →
eligibility → L1 lookup → upstream → output checks → L1 write → settle.

L1 is best effort: Redis errors on read or write are logged by class and the request goes
on to the model (FM-2). The write happens after the answer is delivered (non-stream: a
background task; stream: the relay's finish hook), so its output PII scan adds no latency.
Answers and digests are never logged.
"""

import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from gateway.api import app_state, sse
from gateway.api.relay import STREAM_HEADERS, Relay
from gateway.api.schemas import ChatCompletionRequest
from gateway.api.upstream import (
    Budget,
    client_closed,
    complete,
    completion_json,
    stream_response,
)
from gateway.auth.lookup import Principal
from gateway.cache.exact import CachedAnswer, CachedUsage, CacheUnavailableError
from gateway.cache.keys import cache_key
from gateway.cache.replay import completion_json as replay_json
from gateway.cache.replay import replay_events
from gateway.guardrails.output import check_answer
from gateway.guardrails.runner import GuardRunner, raise_if_blocked
from gateway.pipeline.context import CacheStatus, CacheTarget, RequestContext
from gateway.pipeline.eligibility import Eligibility, IneligibleReason, check_eligibility
from gateway.providers.base import Usage
from gateway.providers.models import resolve_model
from gateway.ratelimit.limiter import Decision
from gateway.ratelimit.tokens import estimate_prompt_tokens, reserve_for

logger = structlog.get_logger(__name__)

CACHE_CONTROL_HEADER = "x-cache-control"
BYPASS = "bypass"


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def with_cache_header(body: ChatCompletionRequest, header: str | None) -> ChatCompletionRequest:
    """`X-Cache-Control: bypass` forces bypass (api.md); any other value changes nothing."""
    if header is not None and header.strip().lower() == BYPASS:
        return body.model_copy(update={"cache": BYPASS})
    return body


async def run_chat(request: Request, body: ChatCompletionRequest) -> Response:
    route = resolve_model(body.model, app_state.settings(request))  # invalid: no tokens taken
    body = with_cache_header(body, request.headers.get(CACHE_CONTROL_HEADER))
    principal: Principal = request.state.principal  # set by require_principal
    gate = app_state.rate_gate(request)
    decision = await gate.admit(
        principal.tenant_id, principal.policy, now_ms=_now_ms(), reserve=reserve_for(body)
    )  # 429 here: the model is never called
    budget = Budget(gate, decision, estimate_prompt_tokens(body))
    try:
        return await _admitted(request, body, principal, route.primary, decision, budget)
    except BaseException:
        await budget.settle(0)  # refused, gone or a bug before any output; no-op if settled
        raise


async def _admitted(
    request: Request,
    body: ChatCompletionRequest,
    principal: Principal,
    model: str,
    decision: Decision,
    budget: Budget,
) -> Response:
    """Steps 5-14 for an admitted request. Every way out settles the budget once."""
    guards = app_state.guards(request)
    outcome = await guards.run(body, principal.policy, tenant=str(principal.tenant_id))
    raise_if_blocked(outcome)  # policy and tenant only from the authenticated key
    request.state.guard_outcome = outcome  # holds raw text: never log, serialize or persist
    eligibility = check_eligibility(body, principal.policy, outcome.result)
    headers = {"X-Model-Used": model, "X-RateLimit-Remaining": str(decision.remaining)}
    if outcome.header is not None:
        headers["X-Guardrail"] = outcome.header
        # "/" not ",": the log filter's SAFE_VALUE allows no commas
        logger.info("guardrail_applied", guardrail="/".join(outcome.labels))
    ctx = _context(request, body, principal, model, eligibility, headers, budget)
    hit = await _lookup(ctx.cache) if ctx.read_cache and ctx.cache is not None else None
    if hit is not None:
        return await _replay(ctx, body, hit)
    structlog.contextvars.bind_contextvars(cache_status=ctx.status.value)
    outgoing = body.model_copy(update={"messages": list(outcome.messages)})  # redacted
    if body.stream:
        return await stream_response(
            request,
            app_state.provider(request),
            outgoing,
            ctx.model,
            ctx.completion_id,
            ctx.request_id,
            _with_status(ctx),
            budget,
            on_complete=_stream_writer(ctx, guards),
        )
    return await _answer(request, ctx, outgoing, guards)


def _context(
    request: Request,
    body: ChatCompletionRequest,
    principal: Principal,
    model: str,
    eligibility: Eligibility,
    headers: dict[str, str],
    budget: Budget,
) -> RequestContext:
    request_id = getattr(request.state, "request_id", None)
    store = app_state.exact_cache(request)
    target = None
    if eligibility.eligible and store is not None:
        target = CacheTarget(
            store=store,
            tenant_id=principal.tenant_id,
            ns=principal.cache_ns,
            digest=cache_key(body, model).digest,
            ttl_s=principal.policy.exact_ttl_seconds,
            model=model,
        )
    return RequestContext(
        request_id=request_id,
        completion_id="chatcmpl-" + (request_id or str(uuid.uuid4())).replace("-", ""),
        model=model,
        tenant=str(principal.tenant_id),
        headers=headers,
        budget=budget,
        cache=target,
        read_cache=target is not None and body.cache == "default",
        status=_status(eligibility),
    )


def _status(eligibility: Eligibility) -> CacheStatus:
    if eligibility.eligible:
        return CacheStatus.MISS
    if eligibility.reason is IneligibleReason.BYPASS:
        return CacheStatus.BYPASS
    return CacheStatus.INELIGIBLE


def _with_status(ctx: RequestContext, status: CacheStatus | None = None) -> dict[str, str]:
    return {**ctx.headers, "X-Cache": (status or ctx.status).header}


async def _lookup(target: CacheTarget) -> CachedAnswer | None:
    """Step 7. Redis trouble is a miss, never an error (FM-2)."""
    try:
        return await target.store.get(target.tenant_id, target.ns, target.digest)
    except CacheUnavailableError as exc:
        logger.warning("cache_unavailable", error_class=type(exc.__cause__ or exc).__name__)
        return None


async def _replay(ctx: RequestContext, body: ChatCompletionRequest, hit: CachedAnswer) -> Response:
    """A hit is charged its stored usage (design section 8) and replayed without delay."""
    structlog.contextvars.bind_contextvars(cache_status=CacheStatus.HIT_L1.value)
    await ctx.budget.settle(hit.usage.prompt_tokens + hit.usage.completion_tokens)
    headers = _with_status(ctx, CacheStatus.HIT_L1)
    created = int(time.time())
    if not body.stream:
        return JSONResponse(
            replay_json(hit, ctx.completion_id, ctx.model, created), headers=headers
        )
    include_usage = sse.wants_usage(body)

    async def events() -> AsyncIterator[str]:
        for event in replay_events(
            hit, ctx.completion_id, ctx.model, created, include_usage=include_usage
        ):
            yield event

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={**STREAM_HEADERS, **headers}
    )


async def _answer(
    request: Request, ctx: RequestContext, outgoing: ChatCompletionRequest, guards: GuardRunner
) -> Response:
    """Non-stream miss: call the model, settle, answer; the cache write runs afterwards."""
    try:
        result = await complete(request, app_state.provider(request), outgoing, ctx.model)
    except BaseException as exc:
        await ctx.budget.settle_failure(exc)
        raise
    if result is None:
        await ctx.budget.settle_cancelled()
        return client_closed()  # a disconnect is never cached
    await ctx.budget.settle_result(result)
    write = BackgroundTask(_write, ctx, guards, result.content, result.finish_reason, result.usage)
    return JSONResponse(
        completion_json(result, ctx.completion_id, ctx.model),
        headers=_with_status(ctx),
        background=write,
    )


def _stream_writer(ctx: RequestContext, guards: GuardRunner) -> Callable[[Relay], Awaitable[None]]:
    async def write(relay: Relay) -> None:
        if relay.completed and not relay.client_gone:  # partial or abandoned: never cached
            await _write(ctx, guards, relay.answer, relay.finish_reason, relay.usage)

    return write


async def _write(
    ctx: RequestContext,
    guards: GuardRunner,
    answer: str,
    finish_reason: str | None,
    usage: Usage | None,
) -> None:
    """Steps 12-13: write only a complete, non-empty, non-refusal answer without PII.
    Never raises: the answer was already delivered."""
    target = ctx.cache
    if target is None:
        return
    try:
        skip = _skip_reason(answer, finish_reason, usage)
        if skip is None and await guards.answer_may_have_pii(answer, tenant=ctx.tenant):
            skip = "output_pii"
        if skip is not None or usage is None:  # usage None is already a skip reason
            logger.info("cache_write_skipped", outcome=skip)
            return
        entry = CachedAnswer(
            answer=answer,
            model=target.model,
            usage=CachedUsage(
                prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens
            ),
            created_at=int(time.time()),
        )
        await target.store.put(target.tenant_id, target.ns, target.digest, entry, target.ttl_s)
    except CacheUnavailableError as exc:
        logger.warning("cache_unavailable", error_class=type(exc.__cause__ or exc).__name__)
    except Exception as exc:  # e.g. a ValidationError, whose text holds the answer: class only
        logger.error("cache_write_failed", error_class=type(exc).__name__)


def _skip_reason(answer: str, finish_reason: str | None, usage: Usage | None) -> str | None:
    rejection = check_answer(answer, finish_reason)
    if rejection is not None:
        return rejection.value
    if usage is None or usage.prompt_tokens < 0 or usage.completion_tokens < 0:
        return "no_usage"  # stored usage is what a hit is charged: never guess it
    return None
