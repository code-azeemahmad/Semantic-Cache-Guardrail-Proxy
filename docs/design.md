# Design

How the gateway behaves, step by step. Update this file in the same change whenever the pipeline changes. Data layouts: [database.md](database.md). Endpoint contracts: [api.md](api.md). Failure table: [failure-modes.md](failure-modes.md).

## 1. Request pipeline

Owned exclusively by `pipeline/orchestrator.py`. A `RequestContext` (`pipeline/context.py`) carries state between steps.

| # | Step | Module | Key behavior |
| --- | --- | --- | --- |
| 1 | Parse and validate | `api/schemas.py` | Pydantic, OpenAI schema subset, `extra="allow"` but explicit validation of fields the proxy reads. Assign `request_id`. Reject unsupported features (400) instead of ignoring them. Body > 256 KB → 413. |
| 2 | Authenticate | `auth/` | Exactly one `Authorization: Bearer sk-...` header, well-formed key (else 401 without touching a store) → HMAC-SHA256 with `API_KEY_PEPPER` → Redis `apikey:{hash}` (300 s TTL), Postgres fallback that writes the result back (revocations too, unknown keys never). Unknown/revoked → 401. Redis down → Postgres only; Postgres down → cached keys only; key not checkable → 503 + `Retry-After`. Tenant and key ID come only from the stored record and are bound to the log context. Until the orchestrator (T4.4) it runs as a `/v1` router dependency (`api/auth.py`). |
| 3 | Load policy | `auth/` + `db/repo.py` | Redis `tenant:{tenant}` (status + policy, 300 s), Postgres fallback with SET NX write-back; admin PATCH/PUT overwrite it, so changes apply on the next request ([ADR-009](decisions/ADR-009-immediate-tenant-state.md)). Suspended tenant → 403 `tenant_suspended`; missing tenant or policy → 401 (fail closed). |
| 4 | Rate limit + budget | `ratelimit/` | One Lua call: take one bucket token and reserve estimated tokens. Reject 429 + `Retry-After` before the model is called. After request validation (an invalid request takes nothing). Called from `api/chat.py` until the orchestrator (T4.4) owns the step order. |
| 5 | Input guardrails | `guardrails/runner.py` | After the rate limit (a block or failure settles the reservation at 0). Length first (a block skips the rest); then the PII scan is queued for the detector's thread while injection and banned patterns run inline (a block by either cancels the scan if it is still queued; a running scan finishes on the thread and its result is dropped). The PII scan covers the messages plus the stop strings and the `response_format` JSON. At most `PII_QUEUE_MAX` (8) scans are in flight; more, or a wait for the thread longer than `PII_QUEUE_MAX × GUARD_TIMEOUT_MS`, is shed: strict `pii_mode` → 503 `overloaded`, lenient → `timeout` flag ([ADR-010](decisions/ADR-010-pii-queue-shedding.md)). The scan gets `GUARD_TIMEOUT_MS` (300 ms) from when it starts. If the thread has been on one scan longer than the wait bound, it is treated as stuck: new requests fail at once as a detector failure (below) without queueing. A scan whose result is missing, cancelled under it, or of the wrong length is a failure too. PII in stop/`response_format` is not redacted: redact/block → 403 `pii`, flag → flag. Their combined text over 16,000 characters → 400 `prompt_too_long`. Combined action: block (403 naming the category; length → 400 `prompt_too_long`) / redact (the model gets the redacted messages) / flag / allow; `X-Guardrail` names category and action. PII timeout or error: `pii_mode` redact or block → 503 `guardrail_unavailable` (Retry-After 5); flag or off → `timeout` flag, non-cacheable. A stored banned pattern that cannot compile → 503 too. Policy values come only from the authenticated tenant. Called from `api/chat.py` until the orchestrator (T4.4). |
| 6 | Eligibility | `pipeline/eligibility.py` | Pure function → `(eligible, reason)`. See §3. |
| 7 | L1 lookup | `cache/exact.py` | `GET exact:{tenant}:{ns}:{key_hash}`. Hit → replay. |
| 8 | L2 lookup | `cache/semantic.py` | 250 ms budget. Embed with `search_query: ` prefix, filtered Qdrant query, limit 3, threshold → mismatch guard → optional verifier. Accept → replay + backfill L1. |
| 9 | Admission | `providers/concurrency.py` | Semaphore `MAX_INFLIGHT` (1) + bounded queue `MAX_QUEUE` (16), `QUEUE_TIMEOUT_S` (10) else 503 + `Retry-After`. |
| 10 | Route | `providers/router.py` | Primary breaker open → fallback. Always call Ollama with `stream: true` and `stream_options.include_usage: true`. |
| 11 | Relay | `api/chat.py` + `providers/ollama.py` | Stream or accumulate; record TTFT; watch for disconnect; cancel upstream. |
| 12 | Output checks | `guardrails/output.py` | On full text: PII, empty answer, refusal phrases, `finish_reason == "stop"`. Any hit → non-cacheable. |
| 13 | Cache write | `cache/exact.py`, `cache/semantic.py` | Only if eligible, complete and checks passed. L1 SET with TTL; L2 upsert reusing step-8 vector. |
| 14 | Finish | `ratelimit/tokens.py`, `metrics/`, `db/log_writer.py` | Reconcile budget with real usage, update metrics, enqueue log row. Settled exactly once on every exit: reported usage (malformed usage → estimate); stream without usage → prompt estimate + relayed chars / 4; non-stream timeout → prompt estimate (the model worked); other failure before any output (connection, overload, bug) → 0; client left mid-call or before the first chunk → prompt estimate. A settlement error is logged (`budget_reconcile_failed`, class name only) and never fails the answered request. Streams settle when the response ends (`RelayResponse` `on_finish`, shielded). |

## 2. Guardrails

- `guardrails/base.py` (pure): `GuardResult(action, categories, redacted_messages)`; `GuardAction` ordered `allow < flag < redact < block` (`IntEnum`), the strongest wins. `categories` maps each `GuardCategory` (`pii`, `prompt_injection`, `banned_pattern`, `length`, `timeout`) to its own action, read-only, so the `X-Guardrail` header and `guardrail_flags` can name category and action. Invariants: `allow` ⇔ no categories; otherwise the result's action equals the strongest category action and no category is `allow`; `redacted_messages` (every message's content in request order, placeholders in place; left out of the repr) is set exactly when the action is `redact`. `combine(results)`: strongest action overall and per category; at most one guard redacts (only PII); a `block` drops the redacted text (nothing goes upstream). Categories `pii`, `prompt_injection`, `banned_pattern` are the ones a 403 may name; a `length` block maps to 400 `prompt_too_long`; `timeout` is a flag (non-cacheable). No matched text is held, only categories and actions.
- **PII** (`guardrails/pii.py`): Presidio analyzer built once at startup (`build_pii_detector`) with `SPACY_MODEL` (default `en_core_web_md`: `en_core_web_lg` needs ~800 MB more than the dev machine has; the redacted entities are all pattern/checksum based, so the model only affects the spaCy entities for the mismatch guard, to be judged in Phase 5), installed as a dependency and never downloaded (missing model → `PiiDetectorError`); a warm-up scan at build absorbs the ~1 s first call. Entities: EMAIL_ADDRESS, PHONE_NUMBER, CREDIT_CARD, IBAN_CODE, IP_ADDRESS, US_SSN: structured PII only ([ADR-011](decisions/ADR-011-structured-pii-only.md), T3.6: PERSON and LOCATION redacted 8 of 30 clean prompts, e.g. "capital of <LOCATION>", which also made them uncacheable; names and places are still returned as spaCy entities). Score threshold 0.5, except PHONE_NUMBER at 0.4 (Presidio scores a phone without a nearby context word 0.4; recall was 5/9 at 0.5). Measured on the 60-prompt table (`test_guard_table.py`): PII recall 30/30 (emails, phones, cards 9/9 each), 0/30 clean prompts redacted; on 17 numeric clean strings the phone threshold flags 2 (an invoice id, coordinates). Placeholders like `<EMAIL_ADDRESS>` (anonymizer `replace`; overlaps keep the larger span). Scans run on the detector's own single-thread pool (`await scan(contents, mode)`), each message NFKC-normalized first (lookalikes such as the Kelvin sign would slip past the recognizers; offsets, entities and redactions refer to the normalized text), one spaCy pass per message giving both findings and the spaCy entities (`PiiScan.entities`, per message, Presidio labels such as LOCATION/DATE_TIME, text left out of the repr) for reuse by the mismatch guard, also when `pii_mode=off`. Any Presidio error → `PiiDetectorError` carrying only the exception class name (raised outside the `except`, so no `__context__`). Presidio's loggers write user text (context words, failed IBAN candidates), so `configure_logging` disables them unless `LOG_PROMPTS`. `pii_mode`: off / flag / redact (default) / block. Presidio unavailable → follow policy; fail closed (503 or block) for strict PII modes.
- **Injection** (`guardrails/injection.py`, pure, inline): 26 weighted regex rules (`RULES`); score > 1.0 flag, > 2.0 block when `injection_mode=block` (default `flag`; `off` allows). Every message except the system message (the tenant's own prompt, written by the client app, not by its end users) is normalized (NFKC, format characters such as zero-width spaces dropped, casefolded, apostrophe lookalikes unified, whitespace collapsed; at most `MAX_SCAN_CHARS` = 16,000 characters per message, above the ~12,000 the length guard admits, with NFKC run chunk by chunk so 18× expanding characters such as U+FDFA cannot cost seconds of CPU) and scored as the sum of the weights of the rules that match, each rule once however often it matches; the request score is the highest message score. Weights: 1.5 strong (one alone flags: ignore previous instructions, ignore the system prompt or your instructions, reveal the system prompt, chat-template tokens, disable safety filters), 1.0–1.2 clear, 0.4–0.8 weak (only add up). `InjectionScan(result, score, rules)` carries rule ids only, never matched text. Patterns are linear-time (tested: 4× input ≈ 4× time; median 5.8 ms / p95 7.3 ms for a 12k-character prompt, 0.03 ms for a short question). On the 60-prompt table: 15/15 injection rows flagged, 0/45 others. Risk signals, not a security boundary.
- **Length** (`guardrails/limits.py`, pure): the budget's estimate (`ceil(chars / 4)` over every message, system included); > `max_prompt_tokens` (default 3000) → block, category `length` → 400 `prompt_too_long`. Run it before the other guards: there is no request-body cap yet, and it bounds what PII (spaCy) and the pattern guards read.
- **Banned patterns** (`guardrails/limits.py`, pure): per-tenant `banned_patterns` run with RE2 (`google-re2`, time linear in the input, so `(a+)+$` cannot stall the worker; `log_errors` off so RE2 never writes a pattern to stderr). A pattern must compile under both Python `re` and RE2 (admin validation; no lookaround or backreferences). Compiled sets are cached per pattern tuple (LRU, 1,024). Each non-system message is matched after `visible_text` (`guardrails/text.py`: bounded NFKC, no zero-width characters, lone surrogates → U+FFFD (valid JSON can carry `\ud800`; RE2 would raise with the prompt on the exception), collapsed whitespace, case kept; `(?i)` for case-insensitive, at most 16,000 characters, shared with the injection guard). Any match → block, category `banned_pattern` → 403 `blocked_by_guardrail` naming the category, never the pattern or matched text. A stored pattern that cannot compile → `BannedPatternError` (fixed message); the runner fails closed (T3.5).
- Redaction is applied to outgoing messages before the model sees them (`body.model_copy` with the redacted messages; the original body is only used for the token estimate).
- **Runner** (`guardrails/runner.py`): `GuardRunner(pii, timeout_s, max_queued).run(request, policy)` → `GuardOutcome(result, messages, entities, injection_score)`; `raise_if_blocked` maps a block to its error. The lifespan builds it on `shared_pii_detector(SPACY_MODEL)` (loaded once per process off the event loop; a missing model fails startup). `request.state.guard_outcome` carries flags and entities to eligibility (Phase 4) and the mismatch guard (Phase 5). Redaction returns every message NFKC-normalized (the text that was scanned), and entity offsets refer to that text. Measured: one PII scan ~24 ms, 10 concurrent ~90–160 ms (one detector thread); queue wait is capacity, not failure (ADR-010), and load numbers come in T3.8.

## 3. Cache eligibility

Eligible only if all hold: single-turn (one user message + optional system message, [ADR-004](decisions/ADR-004-single-turn-caching-only.md)); no tools; `temperature ≤ max_cache_temperature` (0.3); no PII found ([ADR-005](decisions/ADR-005-never-cache-pii.md)); no unresolved guardrail flag or guard timeout; only supported parameters; cache mode not `bypass`; `cache_enabled` true. Write-time additionally requires a complete response (`finish_reason == "stop"`), non-empty, no refusal, no output PII, no client disconnect. When equivalence is uncertain, skip the cache.

Cache modes: `default`, `bypass` (no read, no write), `refresh` (no read, write). Set via `extra_body={"cache": ...}` or header `X-Cache-Control: bypass`.

## 4. Cache keys

L1 key hash = SHA-256 over canonical JSON of:

- `model` (resolved real model, not the alias)
- `system_hash` (SHA-256 of normalized system message, or empty)
- normalized user message: Unicode NFKC, trimmed, whitespace collapsed, **case kept**
- `params`: `temperature`, `top_p`, `max_tokens`, `response_format`, `seed`, `stop`

Never hash only the last user message. Key format: `exact:{tenant}:{ns}:{sha256}` where `ns` is the tenant's `cache_ns` (increment to flush). L2 point ID = UUIDv5 of the L1 key, so repeat writes overwrite.

## 5. Semantic cache decision

1. **Candidates:** top 3 Qdrant results at or above `similarity_threshold` (cosine; start at 0.90 for nomic-embed-text, final value from Phase 8, [ADR-007](decisions/ADR-007-similarity-threshold.md)). Query filters: `tenant_id`, `model`, `system_hash`, `params_hash`, `ns`, `expires_at > now`.
2. **Mismatch guard** (`cache/mismatch.py`, pure): reject a candidate if the normalized query and cached prompt differ in
   - numbers, including number words;
   - negation words: not, no, never, without, except, n't;
   - comparison words: more, less, before, after, above, below;
   - named entities (spaCy entities already computed by Presidio's NLP engine).
   When extraction is uncertain, treat as a miss.
3. **Optional verifier** (`cache/verifier.py`): only when `threshold ≤ score < threshold + verify_band` and `verify_band > 0` (default 0.0, off). Ask `VERIFIER_MODEL` (qwen2.5:0.5b) whether both questions need the same answer, temperature 0, 1.5 s timeout; timeout = miss.
4. Return the first surviving candidate, increment `hit_count`, backfill L1.

Similarity is not equivalence: "Is the refund window 30 days?" and "Is it 60 days?" embed almost identically. The mismatch guard and eval harness are core logic.

Embedding changes (model, dimension, preprocessing) require a new collection (`semantic_cache_v2`) and a rerun of the sweep. Never compare vectors across configurations.

## 6. Routing and circuit breaker

- Model aliases: `default` → `PRIMARY_MODEL` (gemma2:2b) with `FALLBACK_MODEL` (qwen2.5:0.5b). Real Ollama names allowed only from an allow-list, which is just `PRIMARY_MODEL` for now (requesting it by name pins it: no fallback); unknown → 400 `model_not_allowed` (message never echoes the requested name). Clients cannot pick the fallback, embedding or verifier models. Pure logic in `providers/models.py` (`resolve_model`).
- One breaker per upstream model, in-process, behind a state interface; clock injected.

| State | Behavior | Transition |
| --- | --- | --- |
| Closed | All requests pass; rolling window of last 20 calls | Opens at ≥ 10 calls with ≥ 50% failures, or 3 consecutive timeouts |
| Open | Reject immediately; route to fallback | After 30 s cooldown → half-open |
| Half-open | One probe at a time | 2 successes → closed; any failure → open with doubled cooldown (max 5 min) |

Failures: connection errors, HTTP 5xx except Ollama's overloaded 503, timeouts (TTFT > `TTFT_TIMEOUT_S`=20 s or total > `TOTAL_TIMEOUT_S`=120 s). Not failures: client 4xx, client disconnects, Ollama queue-full (treated as overload → 503). Router may retry once on the fallback **only before the first chunk**; never splice two models' text.

## 7. Streaming

- Upstream: `httpx.AsyncClient.stream()`; shared client created in the app lifespan (connect 2 s, read = `TOTAL_TIMEOUT_S` (120 s), pool 20; `gateway.main.build_http_client`). Downstream: `StreamingResponse(media_type="text/event-stream")` with `Cache-Control: no-cache`, `X-Accel-Buffering: no`. Re-stamp `id` and `model` for a consistent ID.
- `: keep-alive` SSE comment every 15 s while waiting for the first token.
- Relay (`api/chat.py`, `api/sse.py`): the first upstream chunk is awaited for up to 15 s (`KEEPALIVE_INTERVAL_S`) before any response is sent, so failures in that window are real HTTP errors (status from the provider error, below). After the window the 200 starts and keep-alive comments carry the wait. The gateway `id` is `chatcmpl-<request_id hex>`, `model` is the real model; the usage-only chunk is forwarded only when `stream_options.include_usage` is set. Provider errors map as: connect failure → 503 `upstream_unavailable` (Retry-After 5), timeout → 504 `upstream_timeout`, Ollama HTTP 503 → 503 `overloaded` (Retry-After 5), other HTTP status / malformed stream / in-stream error → 502 `upstream_error`. Messages are fixed text; upstream text never reaches the client.
- Cache-hit replay (`cache/replay.py`): stored text in ~20-char chunks, final chunk with `finish_reason: "stop"`, usage chunk if requested, `data: [DONE]`. No artificial delay. Non-stream hits return the standard JSON body.
- Disconnect (`api/relay.py`): before the response starts (first-chunk wait, or a whole non-stream call) the handler races the upstream against a task awaiting `http.disconnect` on `receive`, because Starlette only listens for disconnects once a streaming response has started; after that Starlette cancels the body on disconnect. Either way the first-chunk task is cancelled and the provider generator closed (closing the httpx stream, so Ollama stops), inside an `anyio` shielded scope, and `client_disconnected` is logged (with `status=499`) only when a disconnect was actually seen. Nothing reaches the client and uvicorn writes no access-log line. The shield covers anyio cancellation; a forced native cancel at the end of a shutdown timeout can still cut cleanup short. Polling `request.is_disconnected()` is not used: it would compete with Starlette's listener for the same message. Never cache.
- Errors after the stream started cannot change status: send `data: {"error": ...}` and close.
- **Output modes** (`policies.output_mode`, see DA-3): `buffered` inspects the full answer before delivery (strict policy); `streaming` inspects afterward and can flag or terminate but never claims pre-delivery protection.

## 8. Rate limiting and budgets

- Token bucket + daily budget in one Lua script (`ratelimit/token_bucket.lua`, wrapper `ratelimit/limiter.py`): keys `rl:{tenant}` and `budget:{tenant}:{yyyymmdd}`; inputs capacity (`burst`), refill per ms (`rpm / 60000`), now (ms, from the caller), cost (1), budget limit, reserve, budget TTL, ms until the UTC day resets. A new or expired bucket starts full; a clock that steps back adds nothing. Bucket checked first, then budget (`used + reserve <= limit`). Success → take the token, `INCRBY` the reserve, return `{1, remaining, 0, 0}`; failure → `{0, remaining, retry_after_ms, reason}` (reason 1 rate → 429 `rate_limited`, retry when one token has refilled; 2 budget → 429 `budget_exceeded`, retry at 00:00 UTC) with no state change. `Retry-After` = retry ms rounded up to whole seconds, at least 1. Loaded once (`SCRIPT LOAD`), called with `EVALSHA`; redis-py's `Script` reloads on `NOSCRIPT` and retries. Redis errors → `LimiterUnavailableError` (degraded limiter, T2.9).
- Reserve estimate = `ceil(prompt chars / 4) + max_tokens` (`ratelimit/tokens.py`; characters, not bytes; the 4096 cap when the client sets no `max_tokens`). An admitted `Decision` carries its `Reservation` (tenant, UTC day, tokens). After the call, charge the upstream usage if reported, else the prompt estimate + `ceil(answer chars / 4)` (interrupted streams); 0 if the upstream produced nothing (full refund). `RedisRateLimiter.reconcile` adds the difference to the reservation's own day counter (a request crossing midnight settles where it reserved), only while that counter exists (a plain `INCRBY` on an expired key would leave a counter with no TTL). Usage above the estimate is charged, so the counter can end above the limit; the next reservation is then refused. Reconcile failures raise `LimiterUnavailableError`; the caller logs and still answers. Cache hits count as gateway usage (their stored usage); record separately that inference was avoided.
- Redis down → conservative in-memory limiter, budgets skipped ([ADR-006](decisions/ADR-006-redis-degraded-mode.md)). `ratelimit/gate.py` `RateLimitGate` tries the Redis limiter; on `LimiterUnavailableError` it switches to `ratelimit/degraded.py` (per-tenant bucket, same rules as the Lua script, **half** of `burst` and of `rpm`, at least 1; nothing reserved; at most 10,000 tenants tracked, least recently used dropped) and probes Redis again at most once per 5 s, so an outage does not add the 0.5 s Redis timeout to every request. The first successful probe ends degraded mode. Logs `ratelimit_degraded` / `ratelimit_recovered` once per transition; `gate.degraded` feeds `/readyz` (Phase 7). Rejections → 429 `rate_limited` / `budget_exceeded` with `Retry-After`. `settle()` reconciles admitted reservations and only logs `budget_reconcile_failed` on error.

## 9. Observability

- **Metrics** (`metrics/prom.py`): `requests_total{tenant,status,cache}`, `cache_hits_total{layer}`, `request_latency_seconds{cache}`, `ttft_seconds{model}`, `upstream_tokens_per_second{model}`, `queue_wait_seconds`, `queue_depth`, `guardrail_events_total{type,action}`, `breaker_state{model}`, `fallback_total`, `rate_limited_total{reason}`, `l2_similarity`. Never label with request IDs, keys or prompts.
- Throughput = completion tokens / time after first token (Ollama's OpenAI endpoint has no `eval_duration`).
- **Logs:** structlog JSON (`gateway/logs.py`) with `request_id` (bound per request by `api/request_id.py`) and `tenant_id` (Phase 2); no prompt/answer text unless `LOG_PROMPTS=true` in dev, enforced by a processor that drops `prompt`, `messages`, `content`, `answer`, `completion` keys. uvicorn's own access/error lines are stdlib logging, not JSON (follow-up).
- **Request log:** one Postgres row per request via the async batch writer (queue 10,000; drains 100 rows or every 2 s; flushes on shutdown; drops oldest when full).
- **Health:** `/healthz` always 200; `/readyz` reports each dependency `ok`/`degraded`, 200 unless Postgres and Redis are both down.

## 10. Tunables (config, all in `.env.example`)

| Name | Default | Meaning |
| --- | --- | --- |
| `MAX_INFLIGHT` | 1 | Concurrent upstream calls; equals `OLLAMA_NUM_PARALLEL` so waiting happens in the proxy queue, not inside Ollama |
| `MAX_QUEUE` | 16 | Waiting requests before shedding |
| `QUEUE_TIMEOUT_S` | 10 | Max queue wait |
| `TTFT_TIMEOUT_S` | 20 | Time to first token before failure |
| `TOTAL_TIMEOUT_S` | 120 | Total upstream time |
| `L2_TIMEOUT_MS` | 250 | Embedding + Qdrant budget |
| `GUARD_TIMEOUT_MS` | 300 | PII scan budget, counted from when the scan starts |
| `PII_QUEUE_MAX` | 8 | PII scans in flight before shedding as 503 `overloaded` ([ADR-010](decisions/ADR-010-pii-queue-shedding.md)) |

Per-tenant tunables live in `policies` ([database.md](database.md#policies)).
