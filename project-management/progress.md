# Progress

Updated at the end of every task. Newest entry first. Record measured numbers here; they feed the README results, ADR-007 and failure-modes.md.

## Status

| Field | Value |
| --- | --- |
| Current phase | Phase 3: Input guardrails |
| Next task | T3.4 length and banned-pattern guards (`guardrails/limits.py`; banned patterns need linear-time matching, see the T2.4 follow-up). Owner: ADR superseding ADR-002 (still open) |
| Last release | none |
| Blockers | Owner's ADR superseding ADR-002; memory: the model working set leaves ~460 MiB in WSL, before Phase 2 adds Postgres and Redis; `make` not on the Claude Code shell's PATH |
| Open decisions | OD-1 … OD-10 ([docs/decisions/README.md](../docs/decisions/README.md#open-decisions)) |

## Phase tracker

| Phase | Status | Started | Finished | Notes |
| --- | --- | --- | --- | --- |
| 0 Foundation | Done | 2026-12-10 | 2026-12-10 | T0.4 deferred to Phase 1 (T1.0) by owner |
| 1 Passthrough | Exit passed | 2026-12-10 | | T1.9 green vs real Ollama (CPU) and mock; ADR pending (owner) |
| 2 Tenants and limits | In progress | 2026-12-10 | | T2.1–T2.4 done |
| 3 Guardrails | In progress | 2026-12-10 | | T3.1–T3.3 done |
| 4 L1 cache | Not started | | | |
| 5 L2 cache | Not started | | | |
| 6 Reliability (v0.1.0) | Not started | | | |
| 7 Observability | Not started | | | |
| 8 Evaluation | Not started | | | |
| 9 Failure and load | Not started | | | |
| 10 Deploy (v1.0.0) | Not started | | | |
| 11 Admin UI (v1.1.0) | Not started | | | |

## Measurements

| Date | What | Value | Target | Commit |
| --- | --- | --- | --- | --- |
| 2026-12-10 | `ollama ps` all models 100% GPU? | **No: 100% CPU** (WSL Ollama; `/dev/dxg` present but no CUDA libs in `/usr/lib/wsl/lib`) | yes | 8db637f |
| 2026-12-10 | qwen2.5:3b TTFT, cold / warm (CPU) | 134 s / 0.27 s; ~9 tok/s warm (40 tokens in 4.3 s) | `TTFT_TIMEOUT_S`=20 | 8db637f |
| 2026-12-10 | 3 models resident (CPU, 4096 ctx): qwen2.5:3b / qwen2.5:0.5b TTFT, embed | 1.2–65 s / 26.7 s / 1.8–8.4 s (paging, 274 MB free) | 20 s / 250 ms | 1c18b2a |
| 2026-12-10 | nomic-embed-text latency, cold / warm (CPU) | 6.2 s / 0.05–0.14 s (first warm call 1.1 s) | L2 budget 250 ms | 8db637f |
| 2026-12-10 | Model sweep, one model loaded at a time (WSL CPU): cold / warm TTFT, tok/s | qwen2.5:0.5b 7.6 s / 0.05 s, 45; qwen3:1.7b 38 / 0.17, 14; gemma2:2b 29 / 0.26, 11; llama3.2:3b 57 / 0.13, 9.5; qwen2.5:3b 87 / 0.72, 5.3; phi4-mini 186 / 0.20, 8.6 | 20 s | f70323f |
| 2026-12-10 | Working set loaded together (primary + qwen2.5:0.5b + nomic) | llama3.2:3b: swap full, 1.4–2.2 tok/s, TTFT 5–16 s (rejected). **gemma2:2b**: load 135 s, settles to TTFT 1.4 s, 7.4 tok/s; embed 1.1 s; fallback 0.6 s; ~460 MiB available | 20 s | f70323f |
| 2026-12-10 | T1.9 e2e vs real Ollama (gemma2:2b): stream / non-stream / hang-up then next first token | pass ×2; 17–21 s / 2.9–5.3 s / 1.5–3.5 s for the whole hang-up test | exit | |
| 2026-12-10 | Presidio + `en_core_web_md` (CPU): load / first call / warm call (short prompt) / process RSS | 5.6 s / 1.4 s / ~8 ms / 378 MB | guard p95 < 80 ms | |
| | Guardrail p95 | | < 80 ms | |
| | HIT-L1 p95 | | < 15 ms | |
| | HIT-L2 p95 | | < 150 ms | |
| | Miss overhead p95 | | < 60 ms | |
| | Backup restore tested | | before v1.0.0 | |

## Log

### 2026-12-10 (T3.3)
- `guardrails/injection.py` (pure, runs inline): 25 weighted rules (4 strong at 1.5, 10 clear at 1.0–1.2, 11 weak at 0.4–0.8) on normalized text (NFKC, zero-width and other format characters dropped, casefold, apostrophes, whitespace). Each rule counts once per message; the system message is not scored; the request score is the highest message score. `check(messages, injection_mode)` → `InjectionScan(result, score, rules)` with rule ids only (safe for logs and `guardrail_flags`).
- Linear time measured: 4× input → 3.5–4.5× time on adversarial repeats (no rule above ~3.5 ms per 100k characters; all 25 rules ~40 ms per 100k characters, normalization ~13 ms per 100k). A first absolute bound (< 50 ms per 100k characters) was too tight for 25 patterns; the test now asserts scaling (ratio < 8 for 4× input) plus < 25 ms for a 12k-character prompt. Measured: 12k characters median 5.8 ms / p95 7.3 ms; a short question 0.03 ms.
- PII audit: PASS (no text leaves the module; rule ids and score are safe for logs and `guardrail_flags`; no ReDoS). Applied: the MEDIUM finding, NFKC expansion as a CPU cost (200k × U+FDFA ≈ 600 KB normalized to 3.6M characters, ~3 s blocking): normalization is now chunked and stops at `MAX_SCAN_CHARS` (16,000), measured 17 ms for that input; apostrophe lookalikes U+2018/U+02BC unified too. Kept by design: system messages are not scored (the tenant's own prompt). **For T3.4/T3.5: there is no request body size cap and Presidio would run spaCy on a huge prompt: check length before the PII and injection guards (or add a body cap) instead of running all four in parallel.** If rule ids become metric labels, one label per id.
- Tests: 67 new unit (a positive sample per rule, 9 benign prompts incl. near-misses such as "ignore the typo above" and "my friend Dan", exact 1.0 and 2.0 boundaries, modes, once-per-rule, max over messages, system skipped, assistant scored, fullwidth/zero-width/case/whitespace obfuscation, linear scaling, no text in the scan, expansion bound, full scan of any admitted prompt, apostrophe lookalikes) → 688 unit; `injection.py` coverage 100%. Recall on real injection prompts is measured in T3.6 (15 of the 60 prompts).

### 2026-12-10 (T3.2)
- `guardrails/pii.py`: `build_pii_detector(SPACY_MODEL)` loads the installed spaCy model (never downloads; missing → `PiiDetectorError`), builds Presidio and warms it up. `PiiDetector.scan(contents, mode)` runs on its own single-thread pool; one spaCy pass per message gives findings (8 entities, score ≥ 0.5) and the spaCy entities for the mismatch guard (`PiiScan.entities`, also when `pii_mode=off`). Modes: off → allow; flag; redact (`<ENTITY_TYPE>` placeholders, every message returned in order); block. Errors carry the exception class name only, no chained cause.
- **Owner decision: `en_core_web_md` instead of `en_core_web_lg`** (`SPACY_MODEL`, default md): lg needs ~800 MB+ resident and the dev machine had ~574 MiB available with Ollama loaded. Added as a pinned wheel URL dependency with presidio-analyzer/anonymizer 2.2.366 (spaCy 3.8.21).
- `GuardResult.redacted_text` → `redacted_messages: tuple[str, ...]` (T3.1 type): redaction applies to every outgoing message, which one string could not hold.
- **Finding for T3.6: phone recall at 0.5 is at risk.** Presidio scores a bare phone number 0.4; only context words ("number", "phone") lift it to 0.75. `call me on +1 650-253-0000` → not detected; `my number is 415-867-5309` → detected. A test pins this gap. Options for T3.6: per-entity threshold for PHONE_NUMBER, or extra context words; decide on the 60-prompt measurements. Also: 555-01xx numbers are reserved as fictional and never match.
- PII audit: PASS with conditions → applied: Presidio loggers disabled unless `LOG_PROMPTS` (they logged context words at DEBUG and failed IBAN candidates at ERROR; also silences the per-request `CARDINAL is not mapped` warning); NFKC before scanning (a Kelvin-sign IBAN was missed, now redacted); `PiiDetectorError` keeps no `__context__`; `log_decision_process=False` explicit; fictional phone number in fixtures. For T3.5: a scan queued when `close()` runs ends with `CancelledError`, not `PiiDetectorError`; handle both.
- Not wired into the app yet: the lifespan builds the detector in T3.5 with the runner (loading it now would add ~6 s and ~300 MB to every app start in integration tests with no caller).
- Tests: 29 new unit on the real model (session fixture: one load per run): placeholder per entity, clean text, modes, message order, per-message entities with offsets, repr without text, thread off the event loop, error text hidden, missing model, closed detector, lookalike normalization, Presidio loggers silent (+ kept with `LOG_PROMPTS`) → 621 unit; guardrails coverage 96–100%, `logs.py` 100%. Unit suite now ~20–34 s (was ~15 s) because spaCy loads once.

### 2026-12-10 (T3.1)
- `guardrails/base.py` (pure): `GuardAction` (`IntEnum`, `allow < flag < redact < block`), `GuardCategory` (`pii`, `prompt_injection`, `banned_pattern`, `length`, `timeout`), frozen `GuardResult(action, categories, redacted_text)` with `categories` a read-only category → action map (design.md listed plain categories; the `X-Guardrail` header and `guardrail_flags` need the action per category), invariants checked on construction, shared `ALLOW`, and `combine()` (strongest wins overall and per category, one redactor at most, block drops the redacted text).
- PII audit: conditional PASS → applied: `redacted_text` left out of the repr (it can still hold PII Presidio missed). Notes for T3.5: a combine error becomes a fixed-message 500; Presidio entities for the mismatch guard travel in a separate `repr=False` type, never on `GuardResult`.
- Tests: 48 new unit (ordering, every invariant, read-only copy, repr without text, combine rules over all 24 input orders, category values in step with `api.errors.GuardrailCategory`) → 592 unit; 100% coverage of `gateway.guardrails`. Not wired into the request path yet (T3.5).

### 2026-12-10 (T2.10, Phase 2 exit)
- `/v1/chat/completions` now runs design steps 4 and 14: after request validation (model check), `RateLimitGate.admit(tenant from the key, policy, reserve_for(body))`; 429 `rate_limited` / `budget_exceeded` + `Retry-After` before the model is called; `X-RateLimit-Remaining` on success. A `Budget` settles exactly once, shielded from cancellation: reported usage; failure before output → 0; client gone mid-call → prompt estimate; streams settle in `RelayResponse` `on_finish` from what the relay saw (usage chunk, else relayed chars). `Relay` counts usage and relayed characters (`sse.chunk_text` / `chunk_usage`). The lifespan builds the gate and preloads the Lua script (Redis down at startup → starts degraded, `ratelimit_script_load_failed`). `create_app(rate_gate=)` for tests (`tests/fakes/ratelimit.py`).
- **Exit (AT-8): 50 parallel HTTP requests, burst 10 → exactly 10 × 200 and 40 × 429 `rate_limited` with `Retry-After`, 20 of 20 runs** (real lifespan, Redis 7, Postgres 16, fake model; ~1 s per run). Budget counter equals reported usage (3 × 11 = 33, also in `GET /admin/tenants`), budget exhaustion → 429 `budget_exceeded`, revocation and suspension immediate for cached keys (401 / 403).
- Reliability review PASS (no blocking). Applied: any settlement error (not only Redis outages) is logged by class name and never fails an answered request, and a failing `on_finish` cannot skip relay cleanup or the disconnect log; malformed upstream usage falls back to the estimate instead of leaving the reservation unsettled; a non-stream timeout charges the prompt estimate (the model worked) instead of 0; a stream whose first chunk arrived counts as produced even if the client never read it; `Relay` built inside the settling `try`. FM-2 and FM-8 rows now state the budget effect. Verified by the reviewer: Redis failures inside the shielded settle are bounded by the 0.5 s socket timeouts (~1 s worst case with a NOSCRIPT reload).
- Tests: 22 new unit (reservation size, settle per path incl. stream mid-failure, bugs, timeout, malformed usage, settlement failures with no text in logs, all three disconnect paths, slow settlement only after the upstream is closed, 429 codes and Retry-After, model not called when limited, invalid request takes nothing, Redis down → degraded) → 544 unit; +4 integration exit → 115 integration; e2e vs real Ollama (gemma2:2b) 3/3 in 4 min 57 s.
- Flake: one full integration run (133 s, ~410 MiB free with Ollama resident) had 1 failure that 3 reruns did not reproduce and the summary did not name. Most likely the T2.9 test that bounded a degraded call at < 50 ms wall time; it now counts Redis calls instead. Watch for repeats.

### 2026-12-10 (T2.9)
- `ratelimit/degraded.py` `InMemoryRateLimiter`: per-tenant bucket with the Lua script's rules at **half** the policy's `burst` and `rpm` (min 1; "conservative" in ADR-006 made concrete), no budgets (nothing reserved), LRU bound of 10,000 tenants.
- `ratelimit/gate.py` `RateLimitGate`: Redis limiter first; on `LimiterUnavailableError` use memory, then re-probe Redis at most once per 5 s (without this every request would wait out the 0.5 s Redis timeout during an outage); first good probe recovers. `ratelimit_degraded` / `ratelimit_recovered` logged once per transition. `admit()` raises 429 `rate_limited` / `budget_exceeded` with `Retry-After`; `settle()` reconciles and logs `budget_reconcile_failed` instead of raising. `degraded` property ready for `/readyz` (Phase 7).
- Not wired into `/v1` yet: that is T2.10, with the exit test through HTTP.
- Tests: 15 new unit (degraded limits, burst/refill/clock/no-state-change, tenant separation, LRU bound; gate: Redis path, 429 mapping with Retry-After, fallback, one log per transition, probe interval, recovery, settle routing and failure) → 522 unit; +2 integration (dead Redis: degraded and the next call answers in < 50 ms; live Redis: admit + settle) → 111 integration.

### 2026-12-10 (T2.8)
- `ratelimit/tokens.py` (pure): `estimate_text_tokens` (ceil chars / 4, characters not bytes), `estimate_prompt_tokens`, `reserve_for` (prompt estimate + `max_tokens`, or the 4096 cap when unset: conservative, refunded on reconcile), `actual_tokens` (reported usage; else prompt estimate + answer chars / 4 for interrupted streams; 0 when the upstream produced nothing), `Reservation`, `reconcile_delta`.
- `RedisRateLimiter`: an admitted `Decision` carries its `Reservation` (tenant, UTC day, tokens); `reconcile(reservation, actual)` applies the difference to the reservation's own day counter through a small Lua script that only touches an existing counter (a plain `INCRBY` after expiry would create a counter without TTL). Zero difference → no Redis call.
- Not wired into requests yet: design steps 4 and 14 belong to the orchestrator (T4.4); T2.10's exit test needs the limiter on `/v1`, so the call goes in with T2.9/T2.10.
- Tests: 14 new unit → 507 unit; +8 integration (reservation on admitted/rejected decisions, refund is spendable again, overrun charged and blocks the next reservation, reconcile after midnight hits the reservation day, expired counter not recreated, Redis down, 20 parallel reconciles exact) → 108 integration.

### 2026-12-10 (T2.7)
- `tests/integration/test_token_bucket.py` now covers the full table on real Redis 7: exactly `burst` admitted from a full bucket; linear refill with fractional tokens (0.5 s → retry 500 ms; 1.5 s → admit, 0.5 left); refill capped at `burst` after long idle; retry time counts the missing fraction (rpm 6 → 7.5 s, `Retry-After` 8); rejections do not delay refill and change no state; **50 parallel / burst 10 → exactly 10 admitted, 20 of 20 runs**; 30 parallel reservations of 90 against 1000 → exactly 11 admitted, counter 990; idle bucket expires (2x full-refill TTL) and comes back full; TTL refreshed on each admit; clock stepping back neither adds nor removes tokens and never moves `ts` back; lowering `burst` caps stored tokens at once; budget resets at 00:00 UTC; reserve 0 passes a spent budget but still takes a bucket token; `load()` with Redis down.
- Mutation check of `token_bucket.lua` (8 hand-made mutants: no capacity cap, `ts` moving back, negative elapsed time, no TTL, state written on rejection, budget off by one, retry ignoring the fraction, new bucket empty): all 8 caught. The first run let 3 survive (clock and no-state-change tests were too weak); both tests were tightened.
- Numbers: 38 token-bucket tests in ~5 s; `gateway.ratelimit` coverage 97% integration-only (target 80%, testing.md). Unit 493; integration 100.

### 2026-12-10 (T2.6)
- `ratelimit/token_bucket.lua`: bucket (`rl:{tenant}`, capacity `burst`, refill `rpm/60000` per ms, starts full, clock steps back add nothing) then daily budget (`budget:{tenant}:{yyyymmdd}`, `used + reserve <= limit`), atomically; a rejection changes nothing. Reply `{allowed, remaining, retry_after_ms, reason}`: the reason (rate / budget) was added to the design so the API can pick `rate_limited` vs `budget_exceeded`; the budget retry (ms to 00:00 UTC) is passed in, so the script does no date maths.
- `ratelimit/limiter.py` `RedisRateLimiter`: `load()` (SCRIPT LOAD at startup), `acquire(tenant, policy, now_ms=, reserve=)` → `Decision` (strictly parsed reply, `retry_after_s` rounded up, ≥ 1). EVALSHA + NOSCRIPT reload via redis-py's `register_script` (checked in the redis-py docs: a direct client reloads and retries; pipelines would not, and none are used). Redis errors → `LimiterUnavailableError` for T2.9. `keys.py`: `rate_key`, `ms_until_next_utc_day`. The `.lua` file ships in the wheel (checked). Not wired into requests yet: the pipeline step comes with T2.8–T2.10.
- Tests: 19 new unit (args, reply parsing incl. malformed replies, Retry-After rounding, key layout, UTC-day reset) → 493 unit; integration 68 (+6 on real Redis 7: first request + TTLs, empty bucket → rate with no state change, budget overrun → budget with no token taken and retry at midnight, exact limit allowed, tenant separation, reload after SCRIPT FLUSH, Redis down). Full behaviour table (refill, concurrency, expiry) is T2.7.

### 2026-12-10 (T2.5)
- `scripts/seed.py` and `scripts/create_key.py` are thin wrappers over `gateway/provisioning.py` (same repo functions and name rules as the admin API). Seed is idempotent and safe against a concurrent seed (the unique name decides). `create_key` prints the plaintext key alone on stdout, once; the key ID, prefix and a "shown once" note go to stderr. Names are validated before any database call; every error is fixed text (exception text can hold the database URL and password). No Redis write needed: new tenants and keys have no cache entry. `repo.find_tenant_by_name` added.
- Tests: 17 unit (missing/invalid config, bad names → exit 2, unreachable or unusual database URLs → fixed text without the password, unprintable key, repr) → 474 unit; integration 62 (+7: concurrent seeds, tenant without policy, seed once and reports existing, `--name`, the printed key hashes to the stored row and resolves to its tenant through the key directory, unknown tenant → exit 1 and no row, both scripts run as files from env vars only).
- Docs: runbook (script usage, stdout/stderr, exit codes; fixed the stale "revoke deletes `apikey:`" line, it overwrites since T2.4), dev-environment, folder-structure.
- Reviews: tenant-isolation PASS, PII auditor PASS. Applied: any driver/URL failure (no async driver for `postgresql://`, `?sslmode=` rejected by asyncpg, port out of range) ends in fixed text instead of a traceback; `NewKey.plaintext` hidden from repr; a key that cannot be printed (closed pipe, full disk) is reported by ID for revocation; `create_api_key` re-checks the tenant in the database (`populate_existing`); seed refuses an existing tenant without a policy; concurrent seeds create one tenant and one policy (test); the script subprocess test checks stderr for the URL, pepper, key and tracebacks.

### 2026-12-10 (T2.4b)
- `auth/tenant_state.py` (`TenantPolicy`, `TenantState`, 300 s TTL), `auth/tenant_store.py` (`RedisTenantCache` on `tenant:{id}`, `PostgresTenantDirectory` → `repo.find_tenant_state`, one join of tenant status and policy row). `Authenticator` now resolves key → tenant state on every request through one shared `auth/read_through.py` (cache, Postgres fallback, SET NX write-back, outage logging); `Principal` carries the tenant's `policy`. Revoked or unknown keys never touch the tenant stores. Suspended → 403 `tenant_suspended`; missing tenant or policy → 401 (fails closed, nothing cached); state uncheckable → 503.
- Admin PATCH status and PUT policy re-read the committed state and overwrite `tenant:{id}` (3 attempts, then 503 + `Retry-After`, idempotent retry), so changes apply on the next request. The retry loop is shared with key revocation. `auth/redis_json.py` holds the Redis JSON cache both caches use; `auth/errors.py` holds `StoreUnavailableError`.
- Tests: 10 new unit (`tests/unit/auth/test_tenant_state.py`: field sets match the table and `PolicyIn`, caching, suspension, cache wins, fail closed, outages, strict JSON) → 457 unit; integration 55 (+7: tenant state cached 300 s, missing policy → 401, Postgres down serves cached state only, suspend/reactivate applies on the next request with B unaffected, PUT policy in cache at once and B untouched, Redis down during suspend → 503 then retry, delayed refresh cannot undo a suspension).
- Reviews: tenant-isolation PASS, PII auditor PASS. Applied: tenant-state writes (commit, re-read, overwrite) are serialized by one in-process lock, so a delayed refresh cannot put `active` back over a later suspension (ADR-001 single worker; deterministic race test fails without the lock); a Postgres failure during the admin re-read logs `admin_tenant_directory_unavailable`; `Principal.policy` left out of reprs (banned-pattern text); log-scan test now covers the `/v1` tenant read path and PATCH.
- Follow-ups (Low): put `tenant_id` inside the cached `TenantState` and reject a mismatch (defence in depth); a policy row that vanishes is handled by deleting `tenant:{id}`, which a stale NX write-back could refill for 300 s (no route deletes policies today; use a tombstone if one ever does); log an invalid Postgres policy row as `tenant_state_invalid` rather than a directory outage. The lock must become a Postgres advisory lock if the gateway ever runs more than one worker.

### 2026-12-10 (T2.4)
- `api/admin.py` + `api/admin_schemas.py`: `require_admin` (`hmac.compare_digest`, always compared, unset token closes admin), tenants (create with policy in one transaction, list with `tokens_today` via one MGET of `budget:{tenant}:{yyyymmdd}`, status patch), keys (plaintext only in the 201 body), revocation (Postgres `revoked_at` once, then `RedisKeyCache.store_revoked` overwrite; 503 if Redis fails, idempotent retry), policy GET/PUT with ranges and compiled, bounded `banned_patterns`. `ConflictError` 409; validation reasons for pattern/too-long; admin field names in error paths. `ADMIN_TOKEN` ≥ 32 chars. `ratelimit/keys.py` holds `budget_key`/`utc_day` for T2.6.
- Closes T2.1/T2.3 review follow-ups: tenant + policy atomic, lowercase tenant names, banned patterns capped and validated, revocation wins races (overwrite vs SET NX write-back), revoke with Redis down fails loudly.
- Tests: 54 new unit (schemas, admin token, every admin route needs it, constant-time compare spy, token never logged) → 447 unit; integration 48 (+13 admin through the real lifespan: key shown once, revocation immediate for a cached key, idempotent, Redis down during revoke → 503 then retry, 404s, policy round trip, fixed 400 texts, usage listing, no plaintext/token in logs).
- Reviews: PII auditor PASS; tenant-isolation PASS for this scope with one High: suspension is stored but not enforced on `/v1` (pre-existing gap, policy loading unassigned; `api.md` now says so). Applied: pathological regexes (`a{4294967296}`) are a 400 not a 500, `Cache-Control: no-store` on all admin responses, 409 only for the `uq_tenants_name` constraint, 3 in-process attempts before a revoke returns 503 (message says the key may stay valid up to 300 s), two-tenant admin test (revoke/policy stay in their tenant), wider log scan (tenant name, banned patterns, key hash, rejected input never logged or echoed).
- Follow-ups: **T3.4** run banned patterns with linear-time matching (`google-re2`, or `regex` with a timeout) before wiring them in: `(a+)+$` compiles fine and would block the single worker for every tenant. **Policy loading** (design step 3): owner chose immediate enforcement → [ADR-009](../docs/decisions/ADR-009-immediate-tenant-state.md), new task T2.4b before T2.5.
- Suspension is stored but not yet enforced: that needs policy loading (design step 3), still unassigned (see T2.3 notes).

### 2026-12-10 (T2.3)
- `auth/lookup.py` `Authenticator`: exactly one `Authorization: Bearer <key>` header, `is_well_formed` before any store call, HMAC, Redis `apikey:{hash}` (300 s, `auth/key_cache.py`, pydantic-validated, invalid value deleted), Postgres fallback (`auth/key_directory.py` → `db/repo.py`) with write-back; revocations cached, unknown keys not. One fixed 401 for every rejection. Redis down → Postgres; Postgres down → cached keys only; uncheckable key → 503 + `Retry-After` 5 s.
- Wiring: `api/auth.py` `require_principal` as the `/v1` router dependency (moves into the orchestrator with T4.4); `request.state.principal`; tenant_id/key_id bound to the log context and unbound per request in `RequestIdMiddleware` (a test runs two requests in one context; it fails without the unbind). Lifespan builds the Redis client (0.5 s timeouts) and the Postgres engine (2 s connect/command, pool 5+5) and fails closed (`StartupConfigError`) without `API_KEY_PEPPER` or `DATABASE_URL`. `create_app(authenticator=...)` for tests; `tests/fakes/auth.py` has in-memory stores and a test key; existing API tests now send it.
- Tests: 57 new unit (lookup paths, header strictness, shared-prefix keys, outages, Redis cache with fakeredis, unreachable Postgres within the connect timeout, API 401/503 shapes, OpenAI SDK `AuthenticationError`, log context) → 391 unit; integration 35 (+8 on real Redis 7 + Postgres 16). Coverage `auth/` + `db/` 97%. e2e (real Ollama, in-memory key stores) 3 passed in 4.5 min.
- Reviews: tenant-isolation and PII auditors PASS (no critical/high). Applied: write-back is `SET NX` (a lookup racing a revocation can no longer re-cache the key as active; integration race test), tenant-spoofing test (body `tenant_id`/`user`, `X-Tenant-Id` ignored), `REDIS_URL` is now a `SecretStr`, malformed `REDIS_URL`/`DATABASE_URL` fail startup with fixed text and a cut exception chain, the log sanitizer redacts any `sk-` value.
- Follow-ups for **T2.4**: revoke writes a revoked `apikey:{hash}` record (overwrite, not NX) after the Postgres commit instead of deleting it, and returns 503 if Redis cannot be written; tenant/key deletion (if ever added) writes revoked records for all its keys. **Phase 10**: unknown-key floods reach Postgres (unknown keys are not cached): per-IP limit at Cloudflare or before auth, and/or a semaphore below the pool size for directory lookups.
- Not in T2.3 (no task owns it yet): loading the policy (design step 3: suspended tenant → 403, missing policy fails closed) and `last_used_at` updates (at most once a minute). Suggest folding both into T2.6/T2.8, which need the policy anyway.
- Note: malformed JSON and oversized bodies are still rejected (400/413) before auth, because FastAPI reads the body before router dependencies; harmless, but auth-before-parse arrives with the orchestrator.

### 2026-12-10 (T2.2)
- `gateway/auth/keys.py` (pure): `generate_key(pepper)` → `IssuedKey(plaintext, prefix, key_hash)`; `sk-` + 32 bytes from `secrets.token_bytes` as fixed-width base62 (43 chars, 46 in all); `hash_key` = HMAC-SHA256 hex with the pepper; `display_prefix` = first 8 chars; `is_well_formed` rejects malformed bearer tokens before hashing. Plaintext hidden from `repr`.
- `API_KEY_PEPPER` must be ≥ 32 chars (checked in config and in `keys.py`); settings now use `hide_input_in_errors`, because pydantic echoed the rejected value in the error (caught by the new test).
- Migration `0002_api_key_prefix_format` (hand-written; autogenerate misses CHECKs): `prefix ~ '^sk-[0-9A-Za-z]{5}$'`. Closes the T2.1 review's prefix follow-up.
- Tests: 33 new unit (format, base62 vectors, HMAC vector, uniqueness over 1000, repr hiding, pepper checks, malformed tokens refused) → 328 unit; integration 27 (a generated key passes the DB checks; bad prefixes rejected; downgrade covers 0002).
- Reviews: tenant-isolation and PII auditors PASS (no critical/high). Applied: `hash_key` refuses malformed tokens with fixed text (an exception could otherwise carry a raw token).
- Follow-ups for **T2.3**: require `API_KEY_PEPPER` at startup (fail closed, never default it); parse `Authorization: Bearer <token>` strictly and check `is_well_formed` before any Redis/Postgres call; look up by `key_hash` only (never prefix; test two keys sharing a prefix in different tenants); tenant only from the validated `apikey:{hash}` value; Postgres fallback checks `revoked_at`; one fixed 401 text for malformed/unknown/revoked; log `key_id` only; pepper read via `get_secret_value()` at the call site. **T2.4**: return the plaintext only in the creation response (never `asdict`/serialize `IssuedKey`); no route moves a key to another tenant; any key-row change deletes `apikey:{hash}`.

### 2026-12-10 (T2.1)
- Phase 2 started by the owner with the ADR superseding ADR-002 still open.
- `gateway/db/models.py`: tenants, api_keys, policies, requests as in database.md, all defaults server-side, CHECKs on every mode/status/value set and on the threshold range (0.5–1.0), cascades from tenants, no FKs on the append-only log, the three log indexes (incl. DESC and partial). First migration `0001_initial_schema` (autogenerated, hand-reviewed). Async Alembic env reads `DATABASE_URL` via config.
- `proxy/Dockerfile` (future proxy image) and a one-off `migrate` Compose service (profile `migrate`); `make up` runs it after the stores are healthy, `make migrate` runs from WSL.
- Tests: 28 unit (schema vs database.md, no DB) (29 after review fixes) → 295 unit total; integration tests on Postgres 16 via testcontainers (defaults, CHECK rejections, cascade, downgrade to base and back, `alembic check` no drift), ~64 s. Compose check with throwaway credentials: `migrate` exits 0, four tables at `0001`, rerun is a no-op.
- No `.env` exists yet: before `make up`, copy `.env.example` and set at least `POSTGRES_*` and `DATABASE_URL` (asyncpg URL to `localhost:5432`).
- Reviews: tenant-isolation and PII auditors both PASS (no critical/high). Applied: `key_hash` lowercase-hex CHECK, `cache_ns >= 1`, `guardrail_flags` object CHECK, cross-tenant cascade and key-hash uniqueness tests, wider `.dockerignore`; integration suite now 21 tests (~20 s warm).
- Follow-ups from the reviews: **T2.2** fix the prefix format and tighten `prefix` (spec says 8 chars; column is `VARCHAR(12)`). **T2.3** missing policy row fails closed (never code defaults); request-log rows take tenant and key only from the authenticated principal, no sentinel tenant for 401s; `model_requested` stores the resolved alias or `unknown`, `guardrail_flags` built from a typed model. **T2.4** create tenant + policy in one transaction; tenants are suspended, never hard-deleted; cap and validate `banned_patterns`; consider unique `lower(name)`. **Phase 10** least-privilege DB roles (proxy INSERT-only on `requests`, superuser only for `migrate`); build the Compose `DATABASE_URL` with escaping (`URL.create`) or reject URL-reserved characters in `POSTGRES_PASSWORD` (today: documented as "keep it URL-safe").
- Memory: with the three models resident WSL had ~360 MiB available; one Postgres container (256 MB limit for the throwaway) ran fine alongside.

### 2026-12-10 (T1.0 decision, T1.9 exit)
- Owner decision: run on this CPU-only laptop (Lenovo 21KG, i7-1355U, 8 GB, Intel UHD) with the models already pulled. Windows-side leftovers from the GPU attempt removed (the five `OLLAMA_*` user variables, the Ollama tray app stopped). Ollama stays the WSL systemd service (CONTEXT_LENGTH 4096, NUM_PARALLEL 1, MAX_LOADED_MODELS 3, KEEP_ALIVE -1).
- Model sweep and working-set test (Measurements): every model is fast once warm; loading and memory are the limits. The earlier 25 s one-token timings were memory contention. A 3B primary next to fallback + embedder exhausts the 3.6 GB WSL VM; `PRIMARY_MODEL` default is now **gemma2:2b** (fallback/verifier qwen2.5:0.5b, embed nomic-embed-text unchanged). Config, tests, README, design, tech-stack, dev-environment updated.
- T1.9: `proxy/tests/e2e/test_phase1_exit.py` (`make test-e2e`, skipped if Ollama is down; warms the models first): OpenAI SDK streaming and non-streaming through the gateway against real Ollama, one id and the real model on every chunk, `finish_reason` stop, usage; a mid-stream hang-up frees Ollama for the next request. Passed twice. The mock half (0 open streams within 1 s) is in the unit suite. 266 unit tests pass.
- `TTFT_TIMEOUT_S` stays 20 s: warm TTFT is 1.4 s, but a cold load (30–135 s) or the first requests after it exceed it. Phase 6 needs a startup warm-up (load primary, fallback and embedder before readiness) and must not count load time as breaker failures; noted for T6.x.
- Risk: ~460 MiB stays available in WSL with the working set loaded; Phase 2 adds Postgres and Redis (Qdrant in Phase 5). If memory runs out, options are a lower `OLLAMA_CONTEXT_LENGTH`, `KEEP_ALIVE` for the fallback, or `memory=` in `.wslconfig` (needs a working `wsl --shutdown`).

### 2026-12-10 (T1.0, Windows GPU check)
- With the owner's OK, Claude ran the Windows side from WSL: `setx` OLLAMA_CONTEXT_LENGTH 8192, NUM_PARALLEL 2, MAX_LOADED_MODELS 3, KEEP_ALIVE 30m, MAX_QUEUE 64 (user scope, saved) and started the Ollama tray app. Its server could not bind 127.0.0.1:11434 (held by `wslrelay`, forwarding the WSL CPU Ollama). The owner's `sudo systemctl disable --now ollama` and `wsl --shutdown` did not take effect in this instance after three attempts (VM boot still 07:14:13, service active/enabled, networking `nat`; only distros: Ubuntu, docker-desktop).
- Workaround tested: Windows `ollama serve` (0.31.1) bound to the WSL adapter `172.26.192.1:11435` is reachable from WSL without a firewall rule. But it found **no NVIDIA GPU**: `inference compute` = CPU only, `total_vram="0 B"`, Intel UHD dropped as integrated. Windows lists no NVIDIA device at all (none present or hidden, no `nvidia-smi`); machine is Lenovo 21KG with Intel UHD Graphics, 7.5 GB RAM (838 MB free at the time). The test server was stopped.
- Consequence: on this machine there is no GPU for Ollama, so ADR-002's premise (RTX 5060, 8 GB VRAM) does not hold here. Owner decision needed (see T1.0).

### 2026-12-10 (T1.2a)
- `api/errors.py` (from the PII audit of T1.2): every `GatewayError` class has a fixed `default_message` (call sites now use them); `GuardrailBlockedError` accepts only a `GuardrailCategory` (`pii`, `prompt_injection`, `banned_pattern`) and refuses text; `TenantSuspendedError` is its own 403 class.
- Validation messages: `<field path>: <reason>`, the reason from a table keyed by pydantic's error type (unknown → `is invalid`), never pydantic's `msg`; our own validator messages are named constants in `schemas.py` and only those are shown; the path keeps schema field names and indexes and stops at anything else; fixed messages for `stop`, malformed JSON and non-object bodies.
- Starlette `HTTPException`s (unknown route 404, wrong method 405 with `Allow`, any other) are OpenAI-shaped with a message chosen by status only, never `detail`.
- PII audit: pass. Applied its follow-ups: framework HTTP errors map only onto documented classes (401 `invalid_api_key`, 413 `request_too_large`, other 4xx → 400 `invalid_request`, 5xx → 500 `internal_error`; no per-instance status, so a non-standard status like 499 no longer crashes into a 500), only `Allow`/`WWW-Authenticate`/`Retry-After` headers are forwarded, the last custom message is gone, odd-body probe cases added as tests.
- Tests first: 50 new (fixed defaults, guardrail enum, 18 validation cases incl. PII in values, odd bodies, location filtering, unknown types, 404/405 and other framework statuses). 266 unit tests pass, `errors.py` 98% (unreached: the handlers' defensive type guards); ruff, mypy clean.

### 2026-12-10 (T1.5a)
- `gateway/logs.py` (from the PII audit of T1.5): with `LOG_PROMPTS` off, a `sanitize` processor keeps only allowlisted keys with scalar values (`SAFE_FIELDS`; dropped key names listed in `dropped_fields`), reduces exceptions (`exc_info`, or an exception under any key) to `error_class`, and replaces non-constant events (f-strings, %-args) with `invalid_event`. Standard-library logging (uvicorn, asyncio, httpx, future libraries) goes through the same chain via `ProcessorFormatter`; only uvicorn's lifecycle loggers keep their message, everything else is `stdlib_log` + logger name; uvicorn's own handlers are replaced; root level follows `LOG_LEVEL`. Tracebacks are never rendered, even in dev.
- Access log: uvicorn's (client IP, raw query string) is off (`--no-access-log` in Makefile/docs) and filtered anyway; `RequestIdMiddleware` writes `request_completed` with method, route template (never the raw path), status, duration. Duplicate `X-Request-Id` headers can no longer occur.
- Request IDs (owner decision): always generated by the gateway; a valid client UUID is kept only as `client_request_id` (logs, request state; planned nullable non-unique column in `requests`). api.md, database.md updated.
- PII audit of this change: FAIL on one HIGH, fixed: uvicorn's `uvicorn.error` logger also writes WebSocket handshake lines (client address + raw query) and lifespan tracebacks, so trusting it by name leaked both. Now only exact uvicorn lifecycle templates keep their text, uvicorn runs with `--ws none` (no WebSocket routes), `uvicorn.access` is disabled outright, string values under allowed keys must be short identifier-like tokens (else `<redacted>`), the access line's method is from a fixed set (`OTHER` otherwise), structlog and stdlib both write to the current stdout, and the test reset forces `log_prompts=False`. Re-probed live: no client address, query or email in any line.
- Tests: autouse fixture resets logging after every test; 29 new or rewritten log tests (renamed/nested keys, credentials, exceptions, event text, stdlib, asyncio "never retrieved", access line, client IDs). 216 unit tests pass, `logs.py` and `request_id.py` 100%; ruff, mypy clean. Live uvicorn: every line JSON, `GET /jane@example.com` logged as route `unmatched`, no query string anywhere.

### 2026-12-10 (T1.8)
- `proxy/tests/fakes/mock_ollama.py`: scriptable mock of Ollama's `/v1/chat/completions` (always streamed, usage chunk, `[DONE]`), `/api/embed` (deterministic unit vectors, 768-d) and `/api/tags`. Failure injection: 500, overloaded 503, malformed JSON, truncated stream, aborted connection; delays before the first token and between chunks; open-stream counter that stays correct on disconnects (counted in the response's own `finally`).
- Served on a real loopback socket by in-process uvicorn (`serve_app`), since httpx's `ASGITransport` buffers responses and cannot show streaming or disconnects.
- 15 new tests: every injected failure reaches the real `OllamaProvider` as the right typed error (503 not a breaker failure; delay past the read timeout = timeout); OpenAI SDK → gateway → mock over TCP, streaming and non-streaming, one id and the real model on every chunk; real client hang-ups mid-stream and before the first token leave 0 open upstream streams within 1 s (the Phase 1 exit check against the mock); 503 → OpenAI error with Retry-After. 181 unit tests pass in ~10 s; disconnect and mock tests stable over 10 repeated runs.
- T1.9 still needs the same SDK run against real Ollama, which waits on T1.0 (Windows GPU Ollama; on WSL CPU a one-token answer takes ~25 s, over `TTFT_TIMEOUT_S`).

### 2026-12-10 (T1.7)
- `api/relay.py`: `Relay` owns the first-chunk task and the provider generator; `release()` cancels/closes both inside an `anyio` shielded scope and is idempotent. `RelayResponse` (a `StreamingResponse`) releases after the response ends for any reason, including a generator parked at `yield` and a body that never started (Starlette 1.10 closes neither).
- Uvicorn 0.56 advertises ASGI spec 2.3, so Starlette listens for `http.disconnect` only once a streaming response has started. Found live: a disconnect during the 15 s first-chunk wait went unnoticed for 11 s (and a non-stream call for its whole duration). Now the handler races the upstream against `watch_disconnect(receive)` in both paths; client gone → upstream cancelled, `client_disconnected` logged, 499 for the access log.
- Ollama provider: remaining `httpx.HTTPError`s (decoding, redirects) → `ProviderProtocolError` (502), from the T1.6 review.
- Tests first: 12 new (raw-ASGI client that disconnects at chosen points: before start with the real 15 s window, during keep-alive, mid-stream, relay parked at `yield` behind a dead socket, non-stream; `Relay` cancellation and idempotent release; two provider mappings). All release within 1 s. 163 unit tests pass, `chat.py` 100%, `relay.py` 99%; API tests stable over 15 repeated runs; ruff, mypy clean. `anyio==4.16.0` now a direct dependency.
- Reliability review: pass, no HIGH. Fixed: the non-stream call's exception is always retrieved (asyncio would log its text); a watcher that fails or receives a non-disconnect message no longer counts as a disconnect (non-stream keeps waiting); `client_disconnected` (with `status=499`) only when a disconnect was actually seen; ASGI 2.4 servers reporting the disconnect via `send` handled quietly instead of a 500; docs corrected (uvicorn writes no access-log line for an abandoned request). Noted: the shield covers anyio cancellation only (a forced cancel at shutdown can cut cleanup short). Unit tests after fixes: 166.
- Live (uvicorn + WSL CPU Ollama, qwen2.5:3b): gateway logged the disconnect within 0.4 s for a cut at 4 s (pre-start), 25 s (keep-alive phase) and a non-stream cut at 5 s. A 1-token probe straight to Ollama afterwards (NUM_PARALLEL=1) took 26 s and 25 s after the latter two, the same as the 25 s baseline, so Ollama stopped; after the 4 s cut it took 46 s, consistent with Ollama finishing the prompt evaluation it was in before honouring the closed connection (not controllable from the gateway). The 25 s baseline for one token is the CPU-paging problem again (TTFT > `TTFT_TIMEOUT_S`); T1.0 still blocks T1.9.

### 2026-12-10 (T1.6)
- `POST /v1/chat/completions` in `api/chat.py` (SSE helpers in `api/sse.py`): resolves the model alias first (400 before any upstream call), calls the injected `ModelProvider` (`create_app(provider=...)`, Ollama by default from the lifespan). Non-stream returns the OpenAI `chat.completion` body; streaming relays chunks re-stamped with `chatcmpl-<request id>` and the real model, `Cache-Control: no-cache`, `X-Accel-Buffering: no`, `X-Model-Used`, ending `data: [DONE]`.
- First chunk awaited up to 15 s before the 200 starts, so early upstream failures are real HTTP errors (503 unavailable/overloaded with Retry-After 5, 504 timeout, 502 otherwise); after that `: keep-alive` comments, and a later failure is a final `data: {"error": ...}` event without `[DONE]`. Usage chunk forwarded only with `stream_options.include_usage`. Fixed error messages; upstream text never reaches clients.
- Tests first: 27 new (34 after review) (fake provider, SSE parsing, error mapping, keep-alive, OpenAI SDK stream + non-stream through ASGI). 145 unit tests pass; ruff, mypy clean.
- Reliability review: pass, no HIGH. Fixed now: a non-provider exception mid-stream ends with an `internal_error` event (was a silent cut); stream errors logged by class only; first-chunk exception always retrieved (asyncio would otherwise log its text); handler cancellation closes the upstream; fallback completion id. Tests assert the upstream generator is closed on every path. Deferred to T1.7/T1.8 (noted in tasks.md): never-started response cleanup, shielded cleanup, real-provider endpoint test. Now 152 unit tests.
- PII audit of T1.5 (logging): pass for current call sites; five MEDIUM hardening items before Phase 2 adds real log calls, tracked as T1.5a.

### 2026-12-10 (T1.5)
- `api/request_id.py`: outermost pure-ASGI middleware; one UUID per request (a valid incoming `X-Request-Id` is kept, anything else replaced, so no header/log injection); stored in `request.state`, bound to structlog contextvars for the request, added to every response (500s from `CatchAllMiddleware` included) and to error bodies.
- `gateway/logs.py`: `configure_logging(settings)` → JSON with level, UTC ISO timestamp, merged context; level filter from `LOG_LEVEL` (now validated, case-insensitive); processor drops `prompt`/`messages`/`content`/`answer`/`completion` unless `LOG_PROMPTS` (forced off in prod).
- Tests first: 17 new. 118 unit tests pass; ruff, mypy clean. Live uvicorn check: IDs on every response, invalid incoming ID replaced.
- Follow-up: uvicorn's own access/error lines are plain stdlib logging, not JSON (route through structlog's `ProcessorFormatter` when deployment logging is set up).

### 2026-12-10 (T1.4)
- `providers/models.py` (pure): `resolve_model` → `ModelRoute(requested, primary, fallback)`; `default` → primary + fallback; primary by real name → pinned, no fallback; fallback/embed/verifier/unknown → 400 `model_not_allowed` with a fixed message (never echoes the name). Allow-list is only `PRIMARY_MODEL` (no new config var; extend when needed).
- `api/chat.py`: `GET /v1/models` in OpenAI list shape (`object: model`, `created: 0`, `owned_by: gateway`); unauthenticated until Phase 2. Shape checked against the installed OpenAI SDK's `Model` type.
- Added `openai==3.66.0` as a dev dependency for API-contract tests; `AsyncOpenAI.models.list()` parses the response through ASGI. Fixed a settings-guard bug found by coverage (missing `app.state.settings` raised `AttributeError` instead of the clear error).
- Tests first: 13 new. 101 unit tests pass; ruff, mypy clean. design §6, api.md, tech-stack updated.

### 2026-12-10 (PII audit of T1.2: fix)
- `pii-privacy-auditor` on b01d810: client responses clean, but **HIGH**: unexpected exceptions escaped the app (Starlette's `ServerErrorMiddleware` always re-raises), so uvicorn would log the full traceback and `str(exc)`, which can hold prompt/answer text. The unit test missed it because `TestClient(raise_server_exceptions=False)` swallows the re-raise.
- Fix (test first, raw ASGI via `httpx.ASGITransport` with a PII marker): `CatchAllMiddleware` inside the server-error layer returns the OpenAI 500, logs only class name, `request_id` and `response_started`, and cleanly ends a stream that already started. Comment added: never log `RequestValidationError` (it renders input values). Test that `app.debug` is off (debug mode would send tracebacks to clients).
- MEDIUM/LOW audit items tracked as T1.2a. 88 unit tests pass.

### 2026-12-10 (T1.3)
- `providers/base.py`: runtime-checkable `ModelProvider` protocol (`stream_chat`, `chat`, `health_check`), frozen `ChatResult`/`Usage`, and provider errors with `counts_as_failure` per design §6 (connection, timeout, 5xx except 503 count; 4xx and 503 do not).
- `providers/ollama.py`: `build_payload` always sends `stream: true` + `include_usage`, the real model name, and only known sampling fields (drops `cache` and unknown extras); SSE parsing skips comments, ends at `[DONE]`, raises on invalid JSON, non-object events, mid-stream `error` events and a stream that ends without `[DONE]`; `chat()` accumulates content, finish_reason, usage; `health_check()` via `/api/tags` (2 s), never raises. Upstream bodies never copied into errors. respx API checked (Context7).
- Tests first: 22 new with respx. 85 unit tests pass, 100% on providers; ruff, mypy clean.

### 2026-12-10 (T1.2)
- `api/schemas.py`: `ChatCompletionRequest` / `ChatMessage` with the api.md rules (non-empty messages, roles, text-only content, temperature 0–2, top_p 0–1, max_tokens 1–4096, ≤ 4 stop strings, `cache` mode); harmless extra fields kept; tools/functions/logprobs/audio/images/`n > 1` rejected with "not supported".
- `api/errors.py`: one `GatewayError` hierarchy covering every api.md status/code, `Retry-After` required (positive) for 429/503; handlers for `GatewayError`, `RequestValidationError` (→ 400 `invalid_request` instead of 422, message = field + reason, never the input) and unexpected exceptions (→ 500 `internal_error`, logged by class name only). Installed by `create_app`. `request_id` is read from `request.state` (set by T1.5).
- Tests first: 41 new (schemas, every error mapping, Retry-After, no prompt echo, malformed JSON, no stack trace). 63 unit tests pass; ruff, mypy clean. api.md updated with the extra rules and the 500 row.
- Deferred to their tasks: model allow-list (T1.4), prompt-token limit (needs token estimation), 256 KB body limit (middleware).

### 2026-12-10 (T1.1)
- Started with owner's OK while T1.0 waits (T1.1–T1.8 use a mock Ollama).
- `create_app(settings=None)` stores settings on `app.state`; lifespan builds one shared `httpx.AsyncClient` (`build_http_client`: base URL `OLLAMA_BASE_URL`, connect 2 s, read/write/pool = `TOTAL_TIMEOUT_S` 120 s, max 20 connections) and closes it on shutdown; `get_http_client(request)` returns it or raises if the lifespan did not run. httpx 0.29 API checked (Context7 + installed signature).
- Tests first (8 in `test_main.py`): timeouts, base URL, pool limit, one shared client across requests, closed after shutdown, clear error outside lifespan, settings kept. 22 unit tests, 100% coverage on `src/gateway`; ruff and mypy clean. design.md §7 notes read = `TOTAL_TIMEOUT_S`.

### 2026-12-10 (T1.0, in progress: switching back to Windows Ollama + GPU)
- Owner chose Windows Ollama with the GPU (ADR-002 as written), so no superseding ADR is needed. The CPU-driven changes (fallback qwen2.5:0.5b, `MAX_INFLIGHT`=1, prompt limit 3000, dev-environment WSL wording) are to be revisited once GPU numbers exist.
- Done by Claude: `%UserProfile%\.wslconfig` written with `networkingMode=mirrored` (takes effect after `wsl --shutdown`).
- Owner steps not yet effective on this machine (checked twice): `sudo systemctl disable --now ollama` (WSL Ollama still active/enabled), Windows `setx` + Ollama restart, `wsl --shutdown` (VM up since 07:14, networking still `nat`). Windows Ollama has only `qwen2.5:3b`.
- Next once effective: verify mirrored networking and Windows server on `localhost:11434`; pull qwen2.5:3b, qwen2.5:0.5b, llama3.2:3b, nomic-embed-text; `ollama ps` 100% GPU; re-measure TTFT and embed latency.

### 2026-12-10 (T1.0, in progress: small-fallback set measured)
- Override live at 09:12:33 (`CONTEXT_LENGTH=4096`, `NUM_PARALLEL=1`). Cold loads: qwen2.5:3b 83 s, qwen2.5:0.5b 11 s, embed 4 s. All three resident (`Forever`), no new OOM, `NRestarts=0`.
- But memory is exhausted (3,400 / 3,674 MB used, 274 MB available) with the Docker stores **not** running, and latency collapses from paging: qwen2.5:3b warm TTFT 65 s then 1.2 s at ~3 tok/s; qwen2.5:0.5b warm TTFT 26.7 s (> 20 s TTFT timeout); embeddings 1.8–8.4 s (L2 budget 250 ms; 0.05 s earlier with one model loaded).
- Conclusion: three resident models on CPU in a 3.6 GB VM do not meet the design's latency budgets. Owner decision needed (see options in the session); T1.0 stays open.

### 2026-12-10 (T1.0, in progress: model set decided)
- Owner chose the small-fallback set: primary `qwen2.5:3b`, fallback `qwen2.5:0.5b` (also the optional verifier), `nomic-embed-text`; `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_CONTEXT_LENGTH=4096`, `KEEP_ALIVE=-1`.
- Code: `FALLBACK_MODEL` default now `qwen2.5:0.5b` (test first). 17 unit tests, ruff, mypy clean.
- Docs: tech-stack (fallback row, memory paragraph), requirements N9 / api / database / design prompt limit 6000 → 3000, design + testing + implementation-plan + README fallback model, dev-environment §1–§6 rewritten for WSL systemd and CPU, roadmap risks, runbook OOM steps, docs-sync-checker cross-doc number.
- Still open for T1.0: owner applies the new systemd override (service still shows 8192 / 2), then I verify `ollama ps` with all three models and no OOM; owner writes the Ollama-host ADR (`/new-adr`) superseding ADR-002, then the ADR index and requirements assumption 1 point at it.
- Owner set `MAX_INFLIGHT`=1 (equals `OLLAMA_NUM_PARALLEL`=1, so waiting happens in the proxy queue with its 10 s limit, not inside Ollama against the 20 s TTFT). Test first; design.md §9/§10, implementation-plan and testing (Phase 6 overload: 30 concurrent at 1/16 → 17 served, 13 rejected), docs-sync-checker updated. ADR-001's context still says `MAX_INFLIGHT=2` / 8 GB GPU; its decision (one worker) stands; the new Ollama-host ADR should note this.
- 09:10 check: systemd override still the old values (8192 / 2), service not restarted since 08:47:52.

### 2026-12-10 (T1.0, in progress: memory limit found)
- Owner applied the systemd override (08:43): `OLLAMA_CONTEXT_LENGTH=8192`, `NUM_PARALLEL=2`, `MAX_LOADED_MODELS=3`, `KEEP_ALIVE=-1`, `MAX_QUEUE=64`.
- Loading qwen2.5:3b (215 s cold) then llama3.2:3b → **kernel OOM-killer killed llama-server** (ollama.service memory peak 2.9 GB); Ollama crashed (SIGSEGV after the failed load) and systemd restarted it at 08:47:52.
- Resources: WSL VM 3.6 GB RAM, 12 CPUs; Windows host 7.5 GB total, 0.8 GB free; no `.wslconfig` (WSL default = half of host RAM). Docker's stores (limits 600m + 1g + 512m) share the same VM.
- Conclusion: the plan's model set (two 3B chat models + embed + optional verifier resident, 8k context, 2 parallel) assumed 8 GB VRAM and does not fit CPU RAM here. Needs an owner decision on models / parallelism / context before T1.0 can close; record it in the Ollama-host ADR.

### 2026-12-10 (T1.0, in progress: facts for the Ollama-host ADR)
- WSL Ollama (`/usr/local/bin/ollama serve`) listens on `127.0.0.1:11434`, context 4096 (no `OLLAMA_CONTEXT_LENGTH` set), runs 100% CPU. `/dev/dxg` exists but no CUDA user-space libs, so the GPU is not exposed to WSL.
- Cold model load dominates: 134 s to first byte for qwen2.5:3b, 6.2 s for the first embedding. Warm: TTFT 0.27 s, ~9 tok/s; embeddings 0.05–0.14 s.
- Container reachability: `host.docker.internal` → fail (000); WSL IP `172.26.204.45` → fail (000, Ollama bound to loopback); `--network host` → 200.
- Implications for the ADR: `OLLAMA_KEEP_ALIVE` must keep models resident (cold start would trip `TTFT_TIMEOUT_S`=20 and the 250 ms L2 budget); the proxy container needs either `network_mode: host` or Ollama on `0.0.0.0` with a reachable address; VRAM sizing in tech-stack.md no longer applies.
- Push note: GitHub `main` still at `5deb396` when checked; local is ahead.

### 2026-12-10 (Phase 0 closed)
- Owner deferred T0.4 (Ollama host, VRAM/CPU check) to Phase 1 as T1.0 and closed Phase 0. Exit evidence: fresh clone of `5deb396` passes the `make up` and `make test` recipes; CI green on the same commit.
- Caveats carried forward: the Makefile itself has not been executed through `make` (not on this shell's PATH); `f428eac`/`2491a10` and this commit are local until pushed from the owner's terminal.

### 2026-12-10 (T0.8)
- Fresh clone of GitHub `main` (`5deb396`) into a scratch dir, throwaway `.env` with dummy Postgres values, `COMPOSE_PROJECT_NAME=scg-fresh` to keep it off the real volumes.
- `make up` recipe: redis 7.4.12, qdrant v1.20.3, postgres 16.16 all `healthy`. `make test` recipe: 17 passed. Lint and `mypy --strict` also clean in the clone. `make down` recipe removed the containers.
- The three throwaway `scg-fresh_*` volumes were deleted with the owner's OK.
- Recipes were run directly because `make` is not on the Claude Code shell's PATH; the owner should run `make up && make test` once to exercise the Makefile itself.
- CI green on `5deb396` (see T0.6).

### 2026-12-10 (T0.7)
- Reviewed requirements.md, design.md, ADR-001, ADR-002 against Phase 0 reality, then ran `docs-sync-checker`.
- **Escalated to owner (not edited):** Ollama runs inside WSL2 on CPU, not native on Windows, so ADR-002 and requirements.md assumption 1 no longer hold and need a superseding ADR (owner runs `/new-adr`). ADR-001's decision stands, but its "8 GB GPU" context does not; `TTFT_TIMEOUT_S`=20 may be too tight on CPU, to be measured in T0.4. WSL Ollama has all four configured models (plus phi4-mini, gemma2:2b, qwen3:1.7b).
- Bug fixed (test first): blank `NAME=` lines from a copied `.env.example` crashed `Settings` or overrode defaults with `""`; now `env_ignore_empty=True`. 17 unit tests pass.
- Doc fixes: `--env-file .env` in failure-modes.md and runbook.md compose commands; `$DC ps redis` in runbook; Qdrant pin wording in implementation-plan.md; `/healthz` marked as landed in Phase 0 (tasks T1.5, implementation-plan, folder-structure); model-name rule notes the config unit test; README status; CI Python patch note in tech-stack. `test_healthz.py` renamed `test_main.py` to follow the `test_<module>` rule.
- **Owner's call (not changed):** `.claude/settings.json` allow-list still has `docker compose -f deploy/compose.yaml ps *` / `logs *` without `--env-file .env`, so those calls would now fail interpolation.

### 2026-12-10 (T0.6)
- `.github/workflows/ci.yml`: one job on ubuntu-latest (push to main, pull_request), `contents: read`, concurrency cancel, 10 min timeout. Actions pinned by commit SHA with version comments: checkout v7.0.1, setup-uv v10.4.2 (uv 0.13.13, Python 3.12, cache keyed on `proxy/uv.lock`). Steps: `uv sync --project proxy --locked`, `make lint`, `make typecheck`, `make test`.
- actionlint (docker image) reports no problems.
- Verified on GitHub: `main` pushed (owner's terminal); CI run on `5deb396` completed with success (https://github.com/code-azeemahmad/Semantic-Cache-Guardrail-Proxy/actions/runs/48461395355). Pushes from the Claude Code shell get 403 (its git credential lacks write access). Integration tests, pip-audit and gitleaks in CI wait for Phase 10 (testing.md section 7).
- OD-4: free Actions minutes assume the repo is public (DA-4); the job is small either way.

### 2026-12-10 (T0.5)
- Tests first (RED: import errors), then `config.py` (pydantic-settings; only home of model names; secrets are `SecretStr | None` until their phase makes them required; `ENV=prod` forces `LOG_PROMPTS` off) and `main.py` (`/healthz` only). 16 unit tests pass, 100% coverage on `src/gateway`.
- `.env.example` (names only, incl. `POSTGRES_*`), `Makefile` (all DA-8 targets; later-phase targets print "not yet implemented" and exit 1), `.pre-commit-config.yaml` (ruff, local `mypy --strict`, gitleaks v8.30.1). `pre-commit install` done; `pre-commit run --all-files` passes all four hooks.
- Checked: ruff format+check clean, `mypy --strict` clean, `/healthz` returns 200 over real uvicorn, no model names outside `config.py` and its test.
- **Makefile not executed:** `make` is still not on this shell's PATH, so I ran the exact commands each target wraps. Run `make lint typecheck test` once in your terminal to confirm.
- Added `asyncio_default_fixture_loop_scope = "function"` to pytest config. Remaining warning: Starlette's TestClient prefers `httpx2` over `httpx`; left alone (new dependency decision, flagged to the owner).
- Open: Ollama is running inside WSL (CPU), not on the Windows host (ADR-002). T0.4 is on hold until the owner writes the superseding ADR.

### 2026-12-10 (T0.3)
- `deploy/compose.yaml` written: `redis:7.4.12`, `qdrant/qdrant:v1.20.3`, `postgres:16.16` (tags looked up on Docker Hub), ports on 127.0.0.1, named volumes, memory limits 600m/1g/512m, healthchecks. Postgres user/password/db come from `.env` via `${VAR:?}` (approved; names added to dev-environment §7; `.env.example` gets them in T0.5).
- `docker compose config -q` passes with dummy vars and fails with a clear message without them.
- Verified in a throwaway project (`-p scg-verify`, dummy Postgres vars passed inline; the real `.env` was not present in the repo root): `up -d --wait` brings redis 7.4.12, qdrant 1.20.3 (reports version 1.20.3, `/readyz` ready) and postgres 16.16 to `healthy`; `redis-cli ping` returns PONG with appendonly yes; `select version()` reports 16.16; ports bound to 127.0.0.1 only; memory limits 600 MiB / 1 GiB / 512 MiB applied; missing `POSTGRES_PASSWORD` fails with a clear message.
- Containers and the three throwaway volumes (`scg-verify_*`) removed with the owner's OK.

### 2026-12-10 (T0.2)
- `proxy/` created with `uv init --package`; `src/gateway/` layout, tool config (ruff `E,F,I,B,UP,ASYNC,S`, mypy strict, pytest asyncio auto + `e2e` marker) in `pyproject.toml`. Pins in docs/tech-stack.md §4, versions looked up on PyPI.
- Only the Phase 0 deps are added; redis, qdrant, sqlalchemy, presidio etc. wait for their phase. Removed the generated author email and `gateway:main` script stub. No `license` field (OD-10 held).
- `uv sync --locked` OK; Python 3.12.16, FastAPI 0.166.0 import verified.

### 2026-12-10 (T0.1)
- Repo kept at `~/projects/Semantic-Cache-Guardrail-Proxy` (Linux filesystem in WSL2, user `ubuntu`); dev-environment.md and folder-structure.md now allow any Linux-filesystem path.
- `git config core.autocrlf input`; `.gitattributes` forces LF.
- Toolchain: uv 0.13.13 (official pinned installer), Python 3.12.16 (`uv python install 3.12`), pre-commit 4.7.0 (`uv tool install`). `make` still missing.
- OD-10 (license) held: no LICENSE file until decided. OD-4 assumed public (DA-4).

### 2026-12-10
- Documentation set created from the merged implementation plan (Level 3). No code yet.
