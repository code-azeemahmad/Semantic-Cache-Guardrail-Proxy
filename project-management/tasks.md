# Tasks

One task at a time, in order. Tick a task only when its tests pass and the matching docs are updated. Phase exit criteria: [../docs/implementation-plan.md](../docs/implementation-plan.md). Use `/next-task` to pick up the next open task.

Legend: `[ ]` open · `[~]` in progress · `[x]` done · **(exit)** = phase exit check.

## Phase 0: Foundation (0.5 d)

- [x] T0.1 Create repo, WSL2 checkout under `~/semantic-gateway` (actual: `~/projects/Semantic-Cache-Guardrail-Proxy`), `core.autocrlf input`; commit this doc set
- [x] T0.2 `uv init proxy`; add runtime and dev deps (incl. pytest-cov); record pins in `docs/tech-stack.md`
- [x] T0.3 `deploy/compose.yaml`: Redis 7, Qdrant ≥ 1.11 pinned, Postgres 16, named volumes, healthchecks
- [ ] T0.4 Set Ollama env vars; `ollama list`; `host.docker.internal` check from a container; `ollama ps` (record VRAM result in progress.md) — **deferred to Phase 1 as T1.0** (owner, 2026-12-10)
- [x] T0.5 `.env.example`, `config.py` (pydantic-settings), Makefile targets, `.pre-commit-config.yaml` (ruff, mypy, gitleaks)
- [x] T0.6 CI workflow: lint + unit tests
- [x] T0.7 Review requirements.md, design.md, ADR-001, ADR-002 against reality
- [x] T0.8 **(exit)** Fresh clone: `make up && make test`; CI green

## Phase 1: Passthrough proxy with streaming (1.5 d)

- [x] T1.0 (from T0.4) Ollama host: owner writes the ADR superseding ADR-002 (Ollama in WSL2, CPU only); Ollama env vars; container → Ollama reachability (`host.docker.internal` or WSL IP); `ollama ps` and CPU latency check, revisit `TTFT_TIMEOUT_S`; record in progress.md — **done 2026-12-10 except the ADR**: owner decided CPU-only on this laptop (no NVIDIA GPU present); Ollama stays a WSL systemd service; models gemma2:2b / qwen2.5:0.5b / nomic-embed-text measured; ADR-016 (supersedes ADR-002) written 2026-12-12
- [x] T1.1 App factory + lifespan with shared `httpx.AsyncClient` (2 s / 120 s / pool 20)
- [x] T1.2 Chat request schema (validation rules from api.md) and `GatewayError` + handler
- [x] T1.2a Error-message hardening (PII audit of T1.2): fixed default messages per `GatewayError` subclass, guardrail errors built from a category enum; validation messages from an allowlist (no raw pydantic `value_error` text, `loc` limited to schema names/indexes); Starlette `HTTPException` (404/405/body parse) mapped to the OpenAI shape; clearer `stop` union message
- [x] T1.3 `ModelProvider` protocol and Ollama provider (non-stream + stream, `include_usage` always)
- [x] T1.4 Model alias map, allow-list, `/v1/models`
- [x] T1.5 Request-ID middleware, structlog JSON (`/healthz` already landed in T0.5)
- [x] T1.6 SSE relay: re-stamp id/model, keep-alive comments, no-cache headers, error event after start
- [x] T1.5a Log hardening (PII audit of T1.5, all MEDIUM): exception values/`exc_info` reduced to class name; `event` must be a snake_case constant (no f-string/%-args text); key allowlist (or case-insensitive, nested, key/auth-aware denylist); stdlib `logging` (uvicorn, asyncio, libraries) routed through the same processors; reset structlog between tests; decide on client-supplied `X-Request-Id` (collides with `requests.request_id unique` on retries; proposal: always generate, keep client value as `client_request_id`); access log without query string/IP
- [x] T1.7 Disconnect handling: cancel and close upstream (from the T1.6 review: a response that never starts must still cancel the first-chunk task and close the upstream generator; run cleanup shielded from cancellation; map remaining `httpx.HTTPError`s, e.g. `DecodingError`, in the Ollama provider)
- [x] T1.8 `tests/fakes/mock_ollama.py` with scripted chunks, delays, errors, open-stream counter; one endpoint test running the real `OllamaProvider` over it (generator crosses tasks)
- [x] T1.9 **(exit)** OpenAI SDK streams vs real Ollama and mock; disconnect → 0 open streams within 1 s

## Phase 2: Tenants, keys, rate limits, budgets (2 d)

- [x] T2.1 SQLAlchemy models for 4 tables; first Alembic migration; `migrate` Compose service
- [x] T2.2 Key generation (`sk-` + 32 bytes base62), HMAC-SHA256 with pepper, prefix
- [x] T2.3 Key lookup: Redis `apikey:{hash}` 300 s, Postgres fallback; 401 paths
- [x] T2.4 Admin auth (constant-time) and tenant/key/policy routes; revocation overwrites the Redis entry with a revoked record
- [x] T2.4b Tenant state per request (ADR-009): Redis `tenant:{id}` + Postgres fallback; suspended → 403; missing policy fails closed; admin PATCH/PUT overwrite
- [x] T2.5 `scripts/seed.py`, `scripts/create_key.py`
- [x] T2.6 `token_bucket.lua` (bucket + budget) with EVALSHA / NOSCRIPT reload
- [x] T2.7 Lua tests: first request, burst, refill, rejection, concurrency, expiration
- [x] T2.8 Token estimation, reservation, reconciliation (`ratelimit/tokens.py`)
- [x] T2.9 Degraded in-memory limiter on Redis errors; 429 with `Retry-After`
- [x] T2.10 **(exit)** 50 parallel / burst 10 → exactly 10 successes over 20 runs; revocation immediate

## Phase 3: Input guardrails (1.5 d)

- [x] T3.1 `GuardResult` and action ordering (`guardrails/base.py`)
- [x] T3.2 Presidio analyzer at startup, entity list, 0.5 threshold, placeholders, thread pool; return spaCy entities
- [x] T3.3 ~25 weighted injection rules; flag > 1.0, block > 2.0 per policy
- [x] T3.4 Length and banned-pattern guards; 403 names category only
- [x] T3.5 Runner: `asyncio.gather`, 300 ms timeout (timeout = flag + non-cacheable); apply redaction
- [x] T3.6 60-prompt table test (DA-7); PII recall ≥ 90% emails/phones/cards
- [x] T3.7 PII-never-logged test (captured log scan)
- [x] T3.8 **(exit)** Guardrail p95 < 80 ms measured; record in progress.md

## Phase 4: Exact-match cache L1 (1 d)

- [x] T4.1 `cache/keys.py`: NFC (ADR-014, was NFKC), trim, collapse whitespace, keep case; every message with its role; canonical JSON params; unit tests
- [x] T4.2 `pipeline/eligibility.py` pure `(eligible, reason)`; unit tests per rule
- [x] T4.3 `cache/exact.py` with TTL and namespace; `cache/replay.py` (SSE + JSON)
- [x] T4.4 Orchestrator v1 (auth → limits → guards → eligibility → L1 → upstream → write); `X-Cache`; bypass/refresh
- [x] T4.5 `/admin/tenants/{id}/cache/flush`
- [x] T4.6 **(exit)** HIT-L1 p95 < 15 ms; whitespace variants match; max_tokens/system change misses; interrupted stream never cached; SDK parses replay

## Phase 5: Semantic cache L2 and mismatch guard (2 d)

- [x] T5.1 `embed()` via `/api/embed` with `search_query: ` prefix; dimension check
- [x] T5.2 `cache/semantic.py`: `ensure_collection()`, `search()`, `upsert()` with mandatory `tenant_id`, all filters, `expires_at > now`
- [x] T5.3 `cache/mismatch.py` (numbers incl. words, negations, comparators, entities); 40 unit cases
- [x] T5.4 Optional `cache/verifier.py` behind `verify_band > 0` (1.5 s timeout = miss)
- [x] T5.5 Orchestrator: L2 after L1 miss (250 ms), backfill L1, reuse vector on write
- [x] T5.6 Tenant isolation tests L1 + L2; 1-second TTL test; Qdrant-stopped test
- [x] T5.7 **(exit)** Paraphrases hit, near-misses miss; isolation and fail-open pass

## Phase 6: Reliability and output checks, MVP (2 d)

- [x] T6.1 `providers/breaker.py` state machine with injected clock; test every transition
- [x] T6.2 `providers/router.py`: primary/fallback, retry on fallback only before first chunk
- [x] T6.3 `providers/concurrency.py`: `MAX_INFLIGHT` 1, queue 16, 10 s timeout → 503 `Retry-After`
- [x] T6.4 TTFT (20 s) and total (120 s) timeouts; Ollama overloaded 503 ≠ breaker failure
- [x] T6.5 `guardrails/output.py`: PII, empty, refusal, finish_reason; `output_mode` (DA-3)
- [x] T6.6 Failure paths: embedding, Qdrant, Redis per failure-modes.md; `/readyz`
- [x] T6.7 **(exit)** Mock 500 → fallback → recovery; 30 concurrent → 17 served / 13 rejected (limits 1/16); nonexistent primary routes to fallback on real Ollama
- [x] T6.8 Tag **v0.1.0**; changelog

## Phase 7: Observability (1.5 d)

- [x] T7.1 `metrics/prom.py` with the metric list; `/metrics`
- [x] T7.2 `db/log_writer.py` batch writer (10,000 / 100 rows / 2 s / flush on shutdown)
- [x] T7.3 `scheduler/run.py`: expired Qdrant points every 15 min; daily prune > 30 days
- [x] T7.4 `compose.observability.yaml`, Prometheus 5 s scrape, provisioned Grafana dashboard
- [x] T7.5 Grafana alerts (breaker, 5xx, queue, Redis degraded)
- [x] T7.6 `/admin/requests` (keyset, max 200), `/admin/stats`
- [x] T7.7 `loadtest/steady.js`
- [x] T7.8 **(exit)** 5-min steady run consistent in Grafana and stats; killed Postgres does not slow requests
- [x] T7.9 (open items before Phase 8, 2026-12-12) every admin route 503 when Postgres is down (`api/admin_db.py`); 256 KB body cap, 413 (`api/body_limit.py`); `/metrics` bearer token (`METRICS_TOKEN`, Compose secret for Prometheus); gateway-not-scraped alert; auth serves stale entries while Postgres is down (OD-11, ADR-017); ADR-016; OD-8 and unset temperature decided

## Phase 8: Evaluation harness (1.5 d)

- [x] T8.1 `eval/build_dataset.py`: QQP 1,000 + 1,000 (fixed seed), ~150 near-misses, ~50 paraphrases (2026-12-12: seed 20261212, pinned GLUE revision, 150 / 50 hand-written, manifest + `--check`)
- [x] T8.2 `eval/sweep.py`: 0.80–0.98 step 0.01, guard off/on, verifier on best (2026-12-12: first run chose 0.95, with 0.90 failing AT-9 at 10/150 because negation affixes and antonyms leaked; after the guard fix and held-out pairs, 0.88 is chosen: QQP dup 45.5%, near-miss 3/180)
- [x] T8.3 Chart + `eval/report/report.md` (2026-12-13: generated by `eval/make_report.py`, deterministic SVG + markdown; latency section waits for T8.4)
- [x] T8.4 `eval/latency_bench.py`: 200 requests, p50/p95 per cache status (2026-12-13: AT-7 passes 19.0x; L1 26/64, L2 216/288, MISS 3,054/5,465 ms p50/p95; 28% of L2 lookups hit the 250 ms deadline)
- [x] T8.5 Finalize ADR-007; migration if default threshold changes; README results (2026-12-13: owner kept 0.90, no migration; README Results filled; OD-13 opened for `L2_TIMEOUT_MS`)
- [x] T8.6 **(exit)** Near-miss wrong-hit ≤ 2%; hit rate stated; reproducible with seed (2026-12-13: 1.1% at 0.90; 39.8% duplicates in README and ADR-007; rebuild byte-identical, cache-free sweep identical without the verifier)

## Phase 9: Failure and load tests (1 d)

- [x] T9.1 `tests/e2e/test_failures.py` (Qdrant/Redis stop-start, invalid primary)
- [x] T9.2 `loadtest/overload.js` (ramp to 50 VUs). AT-6 accepted as host-limited (owner, 2026-12-13): refusals within 1 s with `Retry-After` and flat memory pass; "no request > 12 s" is not measurable on the laptop (model starved by memory)
- [x] T9.3 Record AT-1..AT-10 results + screenshots in failure-modes.md (2026-12-13: §4 table, AT-4 store test, Grafana steady run in §4.1)
- [x] T9.4 **(exit)** All ten acceptance tests pass (2026-12-13; AT-6 counted as a pass, host-limited, owner's decision)

## Phase 10: Deployment, hardening, docs (1.5 d)

- [ ] T10.1 Multi-stage non-root Dockerfile, spaCy baked in
- [ ] T10.2 `compose.prod.yaml`: restart, limits, no published store ports, Qdrant API key, Postgres password
- [ ] T10.3 Cloudflare Tunnel (API `/v1/*`, Grafana), Access, block `/admin`, `/metrics`, `/readyz`
- [ ] T10.4 CI: integration tests, image build, pip-audit, gitleaks, GHCR push on tags; Dependabot
- [ ] T10.5 `scripts/backup.sh` + one tested restore
- [ ] T10.6 Security checklist complete (security.md §7)
- [ ] T10.7 README (10-minute quickstart verified by a fresh clone), ADRs, runbook final
- [ ] T10.8 **(exit)** Definition of Done met; tag **v1.0.0**; resume line filled

## Phase 11 (V1.1): Next.js admin UI (2–3 d)

- [ ] T11.1 `/admin/playground/nearest` (tenant's own redacted entries only)
- [ ] T11.2 Next.js App Router + Tailwind + TanStack Query; OpenAPI-generated types; server-side `ADMIN_TOKEN`
- [ ] T11.3 Pages: Overview, Requests, Guardrails, Playground, Tenants and keys; Cloudflare Access
- [ ] T11.4 **(exit)** Playground reproduces eval verdicts for 10 pairs; tag v1.1.0
