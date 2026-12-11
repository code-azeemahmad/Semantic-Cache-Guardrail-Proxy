# Failure modes

What the gateway does when something breaks, and the measured results of the drills. Every row has an integration or e2e test. Use the `/failure-drill` skill to run a drill and record the result here.

## 1. Behavior table

| # | Failure | Behavior | Client sees | Test |
| --- | --- | --- | --- | --- |
| FM-1 | Qdrant down, slow (the L2 step, embed + Qdrant + NER + guard, over `L2_TIMEOUT_MS`; client timeout 2 s as a backstop), an HTTP error, the collection missing, or at startup a collection with another size or distance (`CollectionMismatchError`): L2 starts off, logs `l2_unavailable` with the class; a search or write failure after start turns it off too; while off, requests skip L2 at once and `ensure_collection` is retried in one background task at most every 30 s (ADR-015). `cache/semantic.py` raises `SemanticCacheUnavailableError` with fixed text and nothing chained (an upsert body holds the prompt and answer); a malformed or out-of-scope stored point is dropped, not an error | Skip L2 (fail open), log the class; a failed L2 write is dropped; L1 still works | Normal answer, `X-Cache: MISS` (or `HIT-L1`) | AT-2; unit `test_semantic.py`, `test_l2.py` (mismatch at start, retry, hung start, search failure keeps the vector), `test_chat_l2.py`; integration `test_semantic_qdrant.py` (unreachable, missing collection), `test_phase5_isolation.py` (stopped: 200, added p95 measured; paused: MISS within the budget, L2 back after unpause) |
| FM-2 | Redis down | Degraded: in-memory limiter at half of each tenant's `burst` and `rpm` (Redis re-probed at most every 5 s; `ratelimit_degraded` / `ratelimit_recovered` logged once per transition), skip L1 (a read or write error is a miss, `X-Cache: MISS`, `cache_unavailable` logged by class; each L1 read can cost the 0.5 s Redis timeout, ~1 s if an invalid entry must be deleted, until Redis answers again; L1 is not yet skipped while the limiter is degraded; the write runs after the response) and budgets, key and tenant state lookup from Postgres (`key_cache_unavailable` / `tenant_cache_unavailable` logged; 0.5 s Redis timeout). Requests admitted before Redis failed still try to settle their budget (≤ 0.5 s each); on failure `budget_reconcile_failed` is logged and the reservation stays charged until that day's counter expires; degraded admissions reserve nothing | Normal answer, warning logged | AT-10; key lookup: `tests/integration/test_auth_stores.py`; L1: `tests/unit/api/test_chat_cache.py::test_redis_down_is_a_miss_not_an_error` |
| FM-2b | Redis down or slow during key revocation, tenant status change, policy replacement or cache flush | The Postgres change is committed; the Redis overwrite (`apikey:` or `tenant:`) is tried 3 times, then 503 + `Retry-After` saying the old state may apply up to 300 s until a retry succeeds (for a flush: answers cached before it may be served up to 300 s); the calls are idempotent (a retried flush increments `cache_ns` again, harmless) | Admin retries | `tests/integration/test_admin_api.py`, `test_cache_flush.py` |
| FM-3 | Postgres down | Auth from the Redis key and tenant caches only (2 s connect/command timeout); a key or tenant state not in the cache cannot be checked → 503 + `Retry-After` (never 401); Redis and Postgres both down → 503. Log queue buffers up to 10,000 rows then drops oldest | Normal answer for known keys | Phase 7 exit; key lookup: `tests/integration/test_auth_stores.py` |
| FM-4 | Primary model fails or times out | Breaker counts it; once open, route to fallback | Answer from fallback, `X-Model-Used` | AT-1 |
| FM-5 | Both models fail | Both breakers open | 503 + `Retry-After` | integration |
| FM-6 | Ollama's own queue full (its overloaded 503) | Overload, **not** a breaker failure | 503 + `Retry-After` | integration |
| FM-7 | Proxy queue full / queue timeout | Shed before calling Ollama. L2 verifier calls (step 8, before admission) are outside the queue: at most one at a time in the process, others are a cache miss; Phase 6 also skips them while the queue is non-empty (ADR-015) | 429 or 503 + `Retry-After` within 1 s | AT-6 |
| FM-8 | Client disconnects (mid-stream, while waiting for the first token, or during a non-stream call) | Cancel upstream and close the httpx stream within 1 s, log `client_disconnected`, never cache (the cache write runs after settlement, only for a stream that sent `[DONE]` and whose client did not leave first; the server's own disconnect after the last byte does not count. On an ASGI 2.3 server a client lost silently while the rest of the answer was already buffered can still let a complete, valid answer be cached). Budget: a disconnect during a non-stream call or before the first chunk charges the prompt estimate; mid-stream, the prompt estimate + relayed chars / 4. Settlement runs after the upstream is closed, so it never counts against the 1 s close | n/a (no response; `client_disconnected` logged) | AT-5 (until then: unit tests in `proxy/tests/unit/api/test_disconnect.py`); cache: `test_disconnect.py::test_a_mid_stream_disconnect_is_never_cached`, `::test_the_same_stream_read_to_the_end_is_cached` |
| FM-9 | Embedding model fails: Ollama down, the `embed()` deadline (`L2_TIMEOUT_MS`, whole call; httpx timeouts are per phase) or the pool wait exceeded, HTTP error (incl. 400 for an input longer than the context: `truncate` is off; an Ollama 503 here is not an FM-6 overload), a body that is not exactly one finite vector (incl. absurd nesting), or a vector whose size is not `EMBED_DIM`. All raise `EmbeddingError` with fixed text and nothing chained; log `error_class` only. A timed-out embed is not cancelled inside Ollama and still uses its CPU; under generation load on CPU, embeds may time out routinely (still to measure under load) | Skip L2 (no L2 write either: no vector); never a breaker failure | Normal answer, `X-Cache: MISS` | unit (`test_embeddings.py`: deadline, cancellation, surrogate, mock Ollama on loopback; `test_l2.py`: failure and timeout are misses; `test_chat_l2.py`: 200 MISS, L1 still written) |
| FM-9b | Verifier (`cache/verifier.py`, only when `verify_band > 0`) slow (1.5 s deadline from the call), failing (any provider error), unparsable reply, or a question over 2,000 characters or empty | Reject that candidate (a miss), never an error; `verify` returns a fixed `VerifyOutcome` label and never raises (cancellation propagates); the gateway's upstream stream is closed on timeout, but prompt evaluation already running inside Ollama may finish anyway (as FM-9). It competes with generation and the fallback (same model as `FALLBACK_MODEL`, `OLLAMA_NUM_PARALLEL=1` per model); a second concurrent verification is shed as `verify:busy` (ADR-015). Called on the provider directly, so it never counts toward the breaker (Phase 6 must pass it the unwrapped provider) | Normal answer | unit `test_verifier.py` (incl. mock Ollama on loopback: timeout frees the upstream); `test_l2.py`: own deadline outside `L2_TIMEOUT_MS`, timeout/error → miss, busy → miss, slot freed after failure, `verify_band=0` makes no call, cancellation propagates |
| FM-10 | Presidio unavailable / PII scan timeout (counted from scan start) / worker stuck on one scan longer than `PII_QUEUE_MAX × GUARD_TIMEOUT_MS` (later requests fail at once, not queued) / scan cancelled or malformed, or a stored banned pattern that cannot compile | `pii_mode` redact or block: fail closed; flag or off: `timeout` flag, non-cacheable; a bad pattern fails closed for its tenant only. Logged `guardrail_unavailable` with `error_class` only. Missing spaCy model: startup fails | 503 `guardrail_unavailable` + Retry-After 5, or the normal answer (uncached) with `X-Guardrail: timeout-flagged` | unit (`test_runner.py`, incl. a scan finished after its loop closed; `test_chat_guardrails.py`) |
| FM-10b | PII scan queue full (`PII_QUEUE_MAX` in flight, or the tenant's half share, ADR-013) or the wait for the detector thread longer than `PII_QUEUE_MAX × GUARD_TIMEOUT_MS` ([ADR-010](decisions/ADR-010-pii-queue-shedding.md)) | Overload, not a guard failure: strict `pii_mode` shed; flag or off: `timeout` flag, non-cacheable. Logged `guardrail_overloaded`. Wait bounded (≤ `PII_QUEUE_MAX × GUARD_TIMEOUT_MS` = 7.2 s, plus the 0.3 s scan budget = 7.5 s per request at the defaults). One tenant holds at most half the slots: a quiet tenant beside one flooding the queue was shed 0/50 (48/50 with the share off) but still waits behind the flood (p95 ~410 ms). Two flooding tenants together can fill the queue. `pii_mode=off` is never shed (no scan) | 503 `overloaded` + Retry-After 5, or the normal answer (uncached) with `X-Guardrail: timeout-flagged` | unit (`test_runner.py`); load: `eval/guard_bench.py` |
| FM-11 | Error after streaming started (upstream failure, or a gateway bug → `internal_error`) | Final `data: {"error": ...}` event, no `[DONE]`, close; logged by error class only; never cached | Partial stream + error event | integration; unit: `tests/unit/api/test_relay_answer.py::test_an_error_mid_stream_is_not_completed` |
| FM-12 | Malformed Ollama response, or an Ollama error status other than 503 (4xx too) | Breaker failure for 5xx and malformed streams; 4xx not counted | 502 `upstream_error` | integration |
| FM-13 | Upstream timeout before the response starts (non-stream, or stream within the first 15 s) | Breaker failure | 504 `upstream_timeout`; after 15 s a stream gets an error event instead | integration |
| FM-14 | Ollama itself down | Not covered by fallback | 503; cache hits still served | e2e |

Status-code rule: 429 for policy rejections (rate limit, budget); 503 for temporary capacity exhaustion.

## 2. Breaker counting

Failures: connection errors, HTTP 5xx except Ollama's overloaded 503, TTFT > 20 s, total > 120 s. Not failures: client 4xx, disconnects. Thresholds and states: [design.md §6](design.md#6-routing-and-circuit-breaker). Tune against real Ollama timings and record changes here.

## 3. Drill procedures

| Drill | How |
| --- | --- |
| Primary fails | Set `PRIMARY_MODEL` to a nonexistent name (not `ollama stop`, which reloads the model); restore after |
| Qdrant / Redis stopped | `docker compose --env-file .env -f deploy/compose.yaml stop qdrant` (or `redis`) mid-test, then `start` |
| Postgres killed | `docker compose ... stop postgres` during `steady.js`; watch latency |
| Overload | `make load-overload` (ramp to 50 VUs) |
| Disconnect | Mock Ollama slow stream; client cancels; assert open streams 0 within 1 s |

## 4. Drill results

Fill in during Phase 9 (date, commit, hardware, numbers, Grafana screenshot path under `docs/img/`).

| AT | Date | Commit | Result | Numbers | Evidence |
| --- | --- | --- | --- | --- | --- |
| AT-1 Primary fails | | | | breaker opened after __ requests | |
| AT-2 Qdrant stopped | | | | added p95 __ ms | |
| AT-3 Tenant isolation | | | | 0 / 100 cross hits | |
| AT-4 PII handling | | | | 0 raw values found | |
| AT-5 Interrupted stream | | | | upstream closed in __ ms | |
| AT-6 Overload | | | | max latency __ s; shed __% | |
| AT-7 Latency | | | | L1 __/__ ms, L2 __/__ ms, MISS __/__ ms | |
| AT-8 Rate limit | 2026-12-10 | T2.10 | pass | 10/50 over 20 of 20 runs (HTTP, real Redis 7 + Postgres 16, fake model) | `tests/integration/test_phase2_exit.py` |
| AT-9 Near-miss | | | | wrong-hit __% at __ | |
| AT-10 Redis stopped | | | | recovered in __ s | |
