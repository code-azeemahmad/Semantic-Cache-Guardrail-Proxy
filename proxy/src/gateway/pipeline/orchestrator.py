"""The request pipeline for POST /v1/chat/completions (docs/design.md section 1).

The only module that knows step order. Steps 2-3 (authentication, tenant state) run before
it as the /v1 router dependency, which leaves the `Principal` on `request.state`: the only
source of tenant, cache namespace and policy. Then: model → rate limit → input guardrails →
eligibility → L1 lookup → L2 lookup → upstream → output checks → L1 + L2 write → settle.

Both caches are best effort: Redis or Qdrant errors are logged by class and the request goes
on to the model (FM-1, FM-2, FM-9). L2 runs only for a tenant with `semantic_enabled`; its
one embedding is reused by the write. An L2 hit is replayed like an L1 hit and backfilled
into L1 after the response. Writes happen after the answer is delivered (non-stream: a
background task; stream: the relay's finish hook), so the output PII scan adds no latency.
Prompts, answers and digests are never logged.
"""

import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from gateway.api import app_state, sse
from gateway.api.relay import STREAM_HEADERS, Relay
from gateway.api.schemas import ChatCompletionRequest
from gateway.api.upstream import (
    Budget,
    admit_slot,
    client_closed,
    complete,
    completion_json,
    stream_response,
    until_gone,
)
from gateway.auth.lookup import Principal
from gateway.auth.tenant_state import TenantPolicy
from gateway.cache.exact import CachedAnswer, CachedUsage, CacheUnavailableError
from gateway.cache.keys import cache_key, normalize_text
from gateway.cache.replay import completion_json as replay_json
from gateway.cache.replay import replay_events
from gateway.cache.semantic import SemanticCandidate
from gateway.db.request_row import RequestFacts
from gateway.guardrails.output import check_answer
from gateway.guardrails.runner import GuardRunner, raise_if_blocked
from gateway.metrics import prom
from gateway.pipeline.buffered import Inspected, inspect_answer, merge_header, sse_events
from gateway.pipeline.context import CacheStatus, CacheTarget, RequestContext
from gateway.pipeline.eligibility import Eligibility, IneligibleReason, check_eligibility
from gateway.pipeline.l2 import L2Scope, SemanticLookup
from gateway.providers.base import Usage
from gateway.providers.concurrency import Slot
from gateway.providers.models import ModelRoute, resolve_model
from gateway.ratelimit.limiter import Decision
from gateway.ratelimit.tokens import estimate_prompt_tokens, reserve_for

logger = structlog.get_logger(__name__)

CACHE_CONTROL_HEADER = "x-cache-control"
BYPASS = "bypass"

L2Write = Callable[[CachedAnswer], Awaitable[None]]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def with_cache_header(body: ChatCompletionRequest, header: str | None) -> ChatCompletionRequest:
    """`X-Cache-Control: bypass` forces bypass (api.md); any other value changes nothing."""
    if header is not None and header.strip().lower() == BYPASS:
        return body.model_copy(update={"cache": BYPASS})
    return body


async def run_chat(request: Request, body: ChatCompletionRequest) -> Response:
    facts = app_state.facts(request)
    facts.stream = body.stream
    route = resolve_model(body.model, app_state.settings(request))  # invalid: no tokens taken
    facts.model_requested = route.requested  # validated: never client-chosen text
    body = with_cache_header(body, request.headers.get(CACHE_CONTROL_HEADER))
    principal: Principal = request.state.principal  # set by require_principal
    gate = app_state.rate_gate(request)
    decision = await gate.admit(
        principal.tenant_id, principal.policy, now_ms=_now_ms(), reserve=reserve_for(body)
    )  # 429 here: the model is never called
    budget = Budget(gate, decision, estimate_prompt_tokens(body), facts)
    try:
        return await _admitted(request, body, principal, route, decision, budget)
    except BaseException:
        await budget.settle(0)  # refused, gone or a bug before any output; no-op if settled
        raise


async def _admitted(
    request: Request,
    body: ChatCompletionRequest,
    principal: Principal,
    route: ModelRoute,
    decision: Decision,
    budget: Budget,
) -> Response:
    """Steps 5-14 for an admitted request. Every way out settles the budget once."""
    model = route.primary  # cache key and L2 scope: only the primary's answers are cached
    guards = app_state.guards(request)
    outcome = await guards.run(body, principal.policy, tenant=str(principal.tenant_id))
    prom.record_guardrail(outcome.result.categories)  # before a block raises: blocks count too
    app_state.facts(request).guardrail_flags.update(
        {
            category.value: action.name.lower()
            for category, action in outcome.result.categories.items()
        }
    )  # categories and actions only, never matched text
    raise_if_blocked(outcome)  # policy and tenant only from the authenticated key
    request.state.guard_outcome = outcome  # holds raw text: never log, serialize or persist
    eligibility = check_eligibility(body, principal.policy, outcome.result)
    headers = {"X-Model-Used": model, "X-RateLimit-Remaining": str(decision.remaining)}
    if outcome.header is not None:
        headers["X-Guardrail"] = outcome.header
        # "/" not ",": the log filter's SAFE_VALUE allows no commas
        logger.info("guardrail_applied", guardrail="/".join(outcome.labels))
    semantic = app_state.semantic(request)
    l1_up = not app_state.rate_gate(
        request
    ).degraded  # FM-2: Redis known down, so skip L1 instead of timing out
    ctx = _context(
        request, body, principal, route, eligibility, headers, budget, semantic, l1_up=l1_up
    )
    l1_read = ctx.read_cache and ctx.l1_up
    hit = await _lookup(ctx.cache) if l1_read and ctx.cache is not None else None
    if hit is not None:
        _mark_status(request, CacheStatus.HIT_L1)
        return await _replay(ctx, body, hit, CacheStatus.HIT_L1)
    l2_write: L2Write | None = None
    if semantic is not None and ctx.semantic is not None:
        found = await semantic.lookup(ctx.semantic, read=ctx.read_cache, now=int(time.time()))
        if found.hit is not None:
            entry = _from_l2(found.hit)
            backfill = BackgroundTask(_backfill, ctx, semantic, found.hit, entry)
            app_state.facts(request).similarity = found.hit.score
            _mark_status(request, CacheStatus.HIT_L2)
            return await _replay(ctx, body, entry, CacheStatus.HIT_L2, backfill)
        if found.vector is not None:
            l2_write = _l2_writer(semantic, ctx.semantic, found.vector)
    _mark_status(request, ctx.status)
    outgoing = body.model_copy(update={"messages": list(outcome.messages)})  # redacted
    slot = await admit_slot(request, app_state.limiter(request))  # step 9; 503 when shed
    if slot is None:
        await budget.settle(0)  # the client left while queued: the model never saw the prompt
        return client_closed()
    if body.stream and principal.policy.output_mode != "buffered":  # buffered: whole answer
        return await stream_response(
            request,
            app_state.router(request),
            outgoing,
            ctx.route,
            ctx.completion_id,
            ctx.request_id,
            _with_status(ctx),
            budget,
            slot,
            on_complete=_stream_writer(ctx, guards, l2_write),
        )
    return await _answer(request, ctx, outgoing, guards, l2_write, slot, principal.policy)


def _context(
    request: Request,
    body: ChatCompletionRequest,
    principal: Principal,
    route: ModelRoute,
    eligibility: Eligibility,
    headers: dict[str, str],
    budget: Budget,
    semantic: SemanticLookup | None,
    *,
    l1_up: bool = True,
) -> RequestContext:
    model = route.primary
    request_id = getattr(request.state, "request_id", None)
    store = app_state.exact_cache(request)
    target = None
    scope = None
    if eligibility.eligible and store is not None:
        key = cache_key(body, model)
        policy = principal.policy
        target = CacheTarget(
            store=store,
            tenant_id=principal.tenant_id,
            ns=principal.cache_ns,
            digest=key.digest,
            ttl_s=policy.exact_ttl_seconds,
            model=model,
        )
        # pii_mode=off: the prompt was never scanned, and L2 stores it as text (ADR-015)
        if semantic is not None and policy.semantic_enabled and policy.pii_mode != "off":
            scope = L2Scope(
                tenant_id=principal.tenant_id,
                ns=principal.cache_ns,
                model=model,
                key=key,
                prompt_norm=_user_prompt(body),
                threshold=policy.similarity_threshold,
                verify_band=policy.verify_band,
                ttl_s=policy.semantic_ttl_seconds,
            )
    return RequestContext(
        request_id=request_id,
        completion_id="chatcmpl-" + (request_id or str(uuid.uuid4())).replace("-", ""),
        model=model,
        route=route,
        tenant=str(principal.tenant_id),
        headers=headers,
        budget=budget,
        cache=target,
        read_cache=target is not None and body.cache == "default",
        semantic=scope,
        status=_status(eligibility),
        l1_up=l1_up,
    )


def _user_prompt(body: ChatCompletionRequest) -> str:
    """The normalized single user message (eligibility guarantees exactly one, and no PII:
    raw PII is never embedded, ADR-005). The system message is in the key's system hash."""
    return normalize_text(next(m.content for m in body.messages if m.role == "user"))


def _status(eligibility: Eligibility) -> CacheStatus:
    if eligibility.eligible:
        return CacheStatus.MISS
    if eligibility.reason is IneligibleReason.BYPASS:
        return CacheStatus.BYPASS
    return CacheStatus.INELIGIBLE


def _flag_output(facts: RequestFacts, labels: tuple[str, ...]) -> None:
    """Buffered-mode output PII as `output_pii` in the log's guardrail flags."""
    for label, action in prom.OUTPUT_PII_ACTIONS.items():
        if label in labels:
            facts.guardrail_flags["output_pii"] = action


def _mark_status(request: Request, status: CacheStatus) -> None:
    """The cache outcome for the access log line and the request metrics (a fixed label)."""
    structlog.contextvars.bind_contextvars(cache_status=status.value)
    app_state.facts(request).cache_status = status.value


def _with_status(ctx: RequestContext, status: CacheStatus | None = None) -> dict[str, str]:
    return {**ctx.headers, "X-Cache": (status or ctx.status).header}


async def _lookup(target: CacheTarget) -> CachedAnswer | None:
    """Step 7. Redis trouble is a miss, never an error (FM-2)."""
    try:
        return await target.store.get(target.tenant_id, target.ns, target.digest)
    except CacheUnavailableError as exc:
        logger.warning("cache_unavailable", error_class=type(exc.__cause__ or exc).__name__)
        return None


async def _replay(
    ctx: RequestContext,
    body: ChatCompletionRequest,
    hit: CachedAnswer,
    status: CacheStatus,
    background: BackgroundTask | None = None,
) -> Response:
    """A hit is charged its stored usage (design section 8) and replayed without delay."""
    prom.record_cache_hit("l1" if status is CacheStatus.HIT_L1 else "l2")
    await ctx.budget.settle_tokens(hit.usage.prompt_tokens, hit.usage.completion_tokens)
    headers = _with_status(ctx, status)
    created = int(time.time())
    if not body.stream:
        return JSONResponse(
            replay_json(hit, ctx.completion_id, ctx.model, created),
            headers=headers,
            background=background,
        )
    include_usage = sse.wants_usage(body)

    async def events() -> AsyncIterator[str]:
        for event in replay_events(
            hit, ctx.completion_id, ctx.model, created, include_usage=include_usage
        ):
            yield event

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={**STREAM_HEADERS, **headers},
        background=background,
    )


def _from_l2(hit: SemanticCandidate) -> CachedAnswer:
    return CachedAnswer(
        answer=hit.answer, model=hit.model, usage=hit.usage, created_at=hit.created_at
    )


async def _backfill(
    ctx: RequestContext, semantic: SemanticLookup, hit: SemanticCandidate, entry: CachedAnswer
) -> None:
    """After an L2 hit is delivered: count the hit and store the answer under this request's
    own L1 key, so a repeat is an L1 hit. Never raises."""
    if ctx.semantic is not None:
        await semantic.record_hit(ctx.semantic, hit)
    if ctx.cache is not None and ctx.l1_up:  # never outlive the L2 entry it came from
        ttl_s = min(ctx.cache.ttl_s, hit.expires_at - int(time.time()))
        if ttl_s >= 1:
            await _put_l1(ctx.cache, entry, ttl_s)


def _l2_writer(semantic: SemanticLookup, scope: L2Scope, vector: tuple[float, ...]) -> L2Write:
    async def write(entry: CachedAnswer) -> None:
        await semantic.write(
            scope,
            vector,
            answer=entry.answer,
            usage=entry.usage,
            created_at=entry.created_at,
            now=int(time.time()),
        )

    return write


async def _put_l1(target: CacheTarget, entry: CachedAnswer, ttl_s: int | None = None) -> None:
    """Never raises: the answer was already delivered."""
    ttl = target.ttl_s if ttl_s is None else ttl_s
    try:
        await target.store.put(target.tenant_id, target.ns, target.digest, entry, ttl)
    except CacheUnavailableError as exc:
        logger.warning("cache_unavailable", error_class=type(exc.__cause__ or exc).__name__)
    except Exception as exc:  # e.g. a ValidationError, whose text holds the answer: class only
        logger.error("cache_write_failed", error_class=type(exc).__name__)


async def _answer(
    request: Request,
    ctx: RequestContext,
    outgoing: ChatCompletionRequest,
    guards: GuardRunner,
    l2_write: L2Write | None,
    slot: Slot,
    policy: TenantPolicy,
) -> Response:
    """A miss answered whole: call the model, settle, answer; the cache write runs afterwards.
    Non-stream requests, and streams for a tenant in `buffered` output mode (inspected first)."""
    try:
        routed = await complete(request, app_state.router(request), outgoing, ctx.route)
    except BaseException as exc:
        await ctx.budget.settle_failure(exc)
        raise
    finally:
        slot.release()  # the model is free as soon as the call ends
    if routed is None:
        await ctx.budget.settle_cancelled()
        return client_closed()  # a disconnect is never cached
    result = routed.result
    await ctx.budget.settle_result(result)  # the model produced it, whatever happens next
    headers = {**_with_status(ctx), "X-Model-Used": routed.model}
    app_state.facts(request).model_used = routed.model
    inspected: Inspected | None = None
    if policy.output_mode == "buffered":
        inspected = await until_gone(
            request,
            inspect_answer(guards, result, pii_mode=policy.pii_mode, tenant=ctx.tenant),
        )
        if inspected is None:
            return client_closed()  # left during the scan: nothing is built, cached or sent
        prom.record_output_labels(inspected.labels)
        _flag_output(app_state.facts(request), inspected.labels)
        merged = merge_header(headers.get("X-Guardrail"), inspected.labels)
        if merged is not None:
            headers["X-Guardrail"] = merged
    write: BackgroundTask | None = None
    if routed.fallback:
        logger.info("cache_write_skipped", outcome="fallback_model")  # never cache a fallback
    elif inspected is not None and inspected.has_pii:
        logger.info("cache_write_skipped", outcome="output_pii")
    else:
        clean = inspected is not None and inspected.clean
        write = BackgroundTask(
            _write,
            ctx,
            guards,
            result.content,
            result.finish_reason,
            result.usage,
            l2_write,
            pii_clear=clean,
        )
    if inspected is not None and outgoing.stream:
        events = sse_events(
            inspected,
            result,
            ctx.completion_id,
            routed.model,
            include_usage=sse.wants_usage(outgoing),
        )
        return StreamingResponse(
            events,
            media_type="text/event-stream",
            headers={**STREAM_HEADERS, **headers},
            background=write,
        )
    shown = result if inspected is None else replace(result, content=inspected.content)
    return JSONResponse(
        completion_json(shown, ctx.completion_id, routed.model),
        headers=headers,
        background=write,
    )


def _stream_writer(
    ctx: RequestContext, guards: GuardRunner, l2_write: L2Write | None
) -> Callable[[Relay], Awaitable[None]]:
    async def write(relay: Relay) -> None:
        if relay.completed and not relay.client_gone:  # partial or abandoned: never cached
            await _write(ctx, guards, relay.answer, relay.finish_reason, relay.usage, l2_write)

    return write


async def _write(
    ctx: RequestContext,
    guards: GuardRunner,
    answer: str,
    finish_reason: str | None,
    usage: Usage | None,
    l2_write: L2Write | None = None,
    *,
    pii_clear: bool = False,
) -> None:
    """Steps 12-13: write only a complete, non-empty, non-refusal answer without PII, to L1
    and (with the step-8 vector) L2. Never raises: the answer was already delivered."""
    target = ctx.cache
    if target is None:
        return
    try:
        skip = _skip_reason(answer, finish_reason, usage)
        if (
            skip is None
            and not pii_clear  # buffered mode already scanned this answer and found nothing
            and await guards.answer_may_have_pii(answer, tenant=ctx.tenant)
        ):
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
    except Exception as exc:  # e.g. a ValidationError, whose text holds the answer: class only
        logger.error("cache_write_failed", error_class=type(exc).__name__)
        return
    if ctx.l1_up:
        await _put_l1(target, entry)
    if l2_write is not None:
        await l2_write(entry)  # never raises


def _skip_reason(answer: str, finish_reason: str | None, usage: Usage | None) -> str | None:
    rejection = check_answer(answer, finish_reason)
    if rejection is not None:
        return rejection.value
    if usage is None or usage.prompt_tokens < 0 or usage.completion_tokens < 0:
        return "no_usage"  # stored usage is what a hit is charged: never guess it
    return None
