# ADR-018: Refuse chat requests before authentication while the admission queue is full

- **Status:** Accepted (owner's choice, 2026-12-13); narrowed to sustained overload by [ADR-020](ADR-020-shorter-model-queue.md)
- **Date:** 2026-12-13
- **Phase:** 9

## Context

AT-6 requires that, at 50 VUs, excess requests get 429/503 + `Retry-After` within 1 s and no request takes over 12 s. Owner's reading for T9.2: refusals that do not wait must arrive within 1 s; a request that waited out its queue may be refused after `QUEUE_TIMEOUT_S`, but still within 12 s. `loadtest/overload.js` failed this in all three runs on the dev laptop (i7-1355U, CPU-only Ollama, WSL2). Over 98% of requests were shed, but in run 2, 655 queue-timeout refusals took up to 19.9 s and served answers up to 21.1 s, and 7 requests got no response within 30 s. Numbers are in `project-management/progress.md` (T9.2).

Measured cause:

- A `/healthz` probe stalled up to 8.0 s (15.0 s under py-spy). During each stall the gateway's main thread, which runs the event loop, ran at 100% of one core.
- It was not paging: no page faults, no swap. It was not the model server starving it: in one stall `llama-server` was idle.
- A py-spy profile shows the loop CPU-saturated for the whole overload (~121 CPU-s in ~150 s). The largest share, 36%, is the per-request API-key lookup in Redis (~10 ms of CPU per `GET`).
- Once the loop is saturated, Redis commands hit their 0.5 s timeout and fall back to Postgres. That adds work, a feedback loop, and loop iterations stretch to seconds.

The reason the shed traffic costs so much: the admission queue (step 9) is the last thing a request reaches. Every refused request first pays for:

- authentication (step 2: HMAC, Redis, perhaps Postgres);
- the tenant policy lookup (step 3);
- the rate-limit Lua call (step 4);
- the guardrails (step 5: queuing a PII scan, injection regexes);
- eligibility and cache lookups (steps 6–8; skipped in the test by `cache: "bypass"`);
- logging.

Assumption, not measured: how much of the ~10 ms per Redis call comes from this 15 W laptop rather than the gateway. The per-request work runs either way.

## Decision

- Before authentication, `/v1/chat/completions` checks the admission limiter (`providers/concurrency.py`). The check runs as a `/v1` dependency ordered before `require_principal`.
- If the queue is full (`waiting >= max_queue`), it raises `OverloadedError`: 503 `overloaded` + `Retry-After: 5` through the single `GatewayError` handler, the same response step 9 gives.
- Nothing else runs for that request: no store is read, no token taken, no guardrail queued.
- The check only reads the limiter's counters: no I/O and no await.
- Step 9 is unchanged. A request that passes the early check can still be refused there (the queue filled meanwhile, or the wait timed out).
- Other routes (`/v1/models`, `/admin`, `/healthz`, `/readyz`, `/metrics`) are not gated.
- The early refusal is logged as `admission_rejected` with `admission_reason=queue_full_early` (field renamed from `reason` in review) and counted in `admission_rejected_total{reason}` and the existing overload metrics without a tenant label (there is no tenant yet). Like other unauthenticated requests, it writes no request-log row.

## Consequences

- **Refusals get cheaper.** While the queue is full, a refused request costs one counter read, the error response and its log line, instead of steps 2–8.
- **Expected AT-6 effect.** Loop saturation and the Redis-timeout feedback should stop under overload, bringing the 1 s and 12 s bounds back within reach. This is an expectation: T9.2 is rerun to measure it.
- **Cache hits are refused too while the queue is full.** Whether a request would hit L1 or L2 is only known after authentication (the key needs the tenant). So during a full queue a request that would have been a cheap hit gets 503, where today it is served. Hits resume as soon as the queue has a free place.
- **A bad or revoked key gets 503, not 401, while the queue is full.** Nothing about the key is revealed, and the client retries after 5 s and then gets its 401.
- **Early refusals are per process, not per tenant.** One tenant filling the queue makes every tenant's requests refused before their own rate limit is checked. Step 9 already shares one queue across tenants; what changes is that the refusal now comes first. Per-tenant fairness of the model queue stays an open question (as for the PII queue before ADR-013).
- **Per-tenant numbers lose some refusals.** `/admin/stats` and the request log do not show early refusals for a tenant.
- **Still open:** a PII wait (up to 7.2 s, ADR-010) before the 10 s admission wait can exceed 12 s. That needs its own decision.
- **Revisit if** the rerun still fails AT-6 (then the per-request cost of steps 2–5 is the next target), or if refusing hits during overload proves too costly.

## Alternatives considered

- **Lower `QUEUE_TIMEOUT_S` or `MAX_QUEUE`:** shortens waits but leaves every refusal paying for steps 2–8, and does not stop the loop saturating.
- **uvicorn `--limit-concurrency`:** very cheap, but its 503 has no OpenAI error shape or `Retry-After`, and it counts every connection, including admin and health checks.
- **Make the Redis path cheaper:** worth doing, but each refusal would still go through auth, the rate limit and the guardrails. Kept as a follow-up if needed.
- **More workers or processes:** conflicts with ADR-001 (one worker; in-memory limiter and queue).
- **Refuse on event-loop lag:** reacts after the loop is already slow, and needs a lag monitor and a threshold to tune.
