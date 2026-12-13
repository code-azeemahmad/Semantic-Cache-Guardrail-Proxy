# Implementation plan

Per-phase work breakdown with exit criteria ("done when"). Task IDs (`T<phase>.<n>`) match [../project-management/tasks.md](../project-management/tasks.md). Create directories only when their phase starts.

## Phase 0: Foundation (0.5 day)

- `uv init proxy`; deps FastAPI, uvicorn, httpx, pydantic-settings, structlog; dev deps ruff, mypy, pytest, pytest-asyncio, respx, pytest-cov.
- `deploy/compose.yaml`: Redis 7, pinned Qdrant (≥ 1.11; v1.20.3 pinned in Phase 0), Postgres 16; named volumes; healthchecks.
- Set Ollama variables ([dev-environment.md](dev-environment.md)), `ollama list`, verify container → Ollama reachability (on this machine: host networking, ADR-016), `ollama ps`.
- `.env.example`, `config.py`, Makefile (targets per DA-8), `.pre-commit-config.yaml` (ruff, mypy, gitleaks), CI for lint + unit tests.
- Confirm `docs/requirements.md`, `docs/design.md`, ADR-001 and ADR-002 (drafted in this doc set) still match.
- **Done when:** a fresh clone runs `make up && make test` and CI is green.

## Phase 1: Passthrough proxy with streaming (1.5 days)

- Shared `httpx.AsyncClient` in lifespan (connect 2 s, read 120 s, pool 20).
- Chat schema; non-stream and stream paths; always `stream_options.include_usage` upstream.
- Model alias map and `/v1/models`; request-ID middleware; structlog (`/healthz` exists since Phase 0).
- Client-disconnect handling: cancel and close the upstream stream.
- `tests/fakes/mock_ollama.py` (scripted chunks, delays, errors, open-stream counter).
- **Done when:** `openai.OpenAI(base_url="http://localhost:8000/v1", api_key="x")` streams against real Ollama and the mock, and the disconnect test sees open streams drop to 0 within 1 s.

## Phase 2: Tenants, keys, rate limits, budgets (2 days)

- SQLAlchemy models, first Alembic migration (4 tables), `migrate` Compose service.
- Key generation, HMAC hashing with `API_KEY_PEPPER`, Redis-cached lookup.
- Admin routes with `ADMIN_TOKEN`; `scripts/seed.py`, `scripts/create_key.py`.
- Token-bucket + budget Lua (EVALSHA, reload on NOSCRIPT); estimation, reservation, reconciliation.
- Degraded in-memory limiter when Redis raises; OpenAI-shaped errors with `Retry-After`.
- **Done when:** 50 parallel requests with burst 10 yield exactly 10 successes over 20 consecutive runs, and revocation is immediate via the admin route.

## Phase 3: Input guardrails (1.5 days)

- `GuardResult`; ordered actions allow < flag < redact < block.
- Presidio analyzer at startup (`en_core_web_md`), structured entity list ([ADR-011](decisions/ADR-011-structured-pii-only.md)), threshold 0.5 (phones 0.4) per [design.md §2](design.md#2-guardrails), in a thread. As built: no neural spaCy components, returns per-text found flags only; NER moves to the mismatch guard ([ADR-012](decisions/ADR-012-tokenizer-only-pii-scan.md)).
- ~25 weighted injection regex rules; length and banned-pattern guards; runner with 0.3 s timeout (as built: one detector thread, bounded queue with a per-tenant half share, ADR-010/ADR-013); redaction applied to outgoing messages.
- **Done when:** the 60-prompt table test passes, PII recall ≥ 90% for emails, phones, cards, guardrail p95 < 80 ms, and a test proves no raw PII in captured logs.

## Phase 4: Exact-match cache L1 (1 day)

- `cache/keys.py`, `pipeline/eligibility.py`, `cache/exact.py`, `cache/replay.py`.
- Orchestrator v1: auth, limits, guardrails, eligibility, L1, upstream, write. `X-Cache`; `cache=bypass|refresh`; `/admin/tenants/{id}/cache/flush`.
- **Done when:** second identical request is `HIT-L1` with p95 < 15 ms locally; whitespace variants match while a different `max_tokens` or system prompt does not; an interrupted mock stream is never cached; replay parses in the OpenAI SDK.

## Phase 5: Semantic cache L2 and mismatch guard (2 days)

- `embed()` against `/api/embed` with `search_query: ` prefix; validate dimension.
- `ensure_collection()` at startup; `search()` and `upsert()` via `AsyncQdrantClient.query_points`.
- `cache/mismatch.py`; optional `verifier.py` behind `verify_band > 0`.
- Orchestrator: L2 after L1 miss (250 ms); backfill L1 on accept; reuse vector for write.
- **Done when:** paraphrases hit and near-misses miss (40 mismatch unit cases); tenant B gets MISS for tenant A's identical prompt on L1 and L2; a 1-second-TTL entry is never returned; a stopped Qdrant still returns 200.

## Phase 6: Reliability and output checks, MVP (2 days)

- Breaker state machine with injected clock; router with fallback retry only before the first chunk.
- `asyncio.Semaphore(MAX_INFLIGHT=1)`, bounded queue `MAX_QUEUE=16`, `QUEUE_TIMEOUT_S=10` (lowered to 2 and 6 by ADR-020 in Phase 9); TTFT and total timeouts.
- Output checks (PII, empty, refusal); `output_mode` (DA-3).
- Embedding, Qdrant, Redis failure paths per [failure-modes.md](failure-modes.md); `/readyz`.
- **Done when:** every breaker transition is unit-tested; mock primary 500 → fallback → back after cooldown; 30 concurrent with limits 1/16 → 17 served, 13 quickly rejected; real Ollama with a nonexistent primary routes to qwen2.5:0.5b. **Tag v0.1.0.**

## Phase 7: Observability (1.5 days)

- Metrics + `/metrics`; async batch log writer (10,000 queue, 100 rows / 2 s, flush on shutdown); scheduler (expired Qdrant points every 15 min, daily prune).
- `deploy/compose.observability.yaml`: Prometheus (5 s scrape), Grafana with provisioned dashboard (hit rate by layer, p50/p95 by cache status, TTFT, queue depth and wait, guardrail events, breaker state, rate-limit rejections, tokens/s) and alerts.
- `/admin/requests`, `/admin/stats`.
- **Done when:** a 5-minute `steady.js` run shows consistent numbers in Grafana and `/admin/stats`, and a killed Postgres does not slow requests.

## Phase 8: Evaluation harness (1.5 days)

- Dataset, sweep, chart, report, latency bench per [evaluation.md](evaluation.md). Finalize ADR-007.
- **Done when:** near-miss wrong-hit ≤ 2% at the chosen threshold, hit rate stated, sweep reproduces with the same seed.

## Phase 9: Failure and load tests (1 day)

- `tests/e2e/test_failures.py` (stop/start Qdrant and Redis mid-test; invalid primary forces fallback).
- `loadtest/steady.js` (5 VUs, 5 min, 60% repeats); `loadtest/overload.js` (ramp to 50 VUs; no request > 12 s; no 5xx except 503).
- Record results and Grafana screenshots in [failure-modes.md](failure-modes.md).
- **Done when:** all ten acceptance tests pass.

## Phase 10: Deployment, hardening and docs (1.5 days)

- Multi-stage non-root Dockerfile with spaCy model baked in; `compose.prod.yaml` (restart policy, memory limits, no published ports except via tunnel).
- Cloudflare Tunnel for API and Grafana; Access in front of Grafana; block `/admin`, `/metrics`, `/readyz` publicly.
- CI: integration tests, image build, pip-audit, gitleaks, image push on tags. `scripts/backup.sh` plus one tested restore.
- README, ADRs, runbook final.
- **Done when:** the Definition of Done in [PRD.md](PRD.md#8-definition-of-done-v100) is met. **Tag v1.0.0.**

## Phase 11 (V1.1): Next.js admin UI (2–3 days)

- App Router, TypeScript, Tailwind, TanStack Query; types from the proxy's OpenAPI schema; route handlers hold `ADMIN_TOKEN` server-side only.
- Pages: Overview, Requests (filters, keyset pagination), Guardrails, Playground (prompt → 5 nearest cached prompts with scores, mismatch verdicts, threshold slider), Tenants and keys. Behind Cloudflare Access.
- Playground shows only the tenant's own redacted entries.
- **Done when:** the playground reproduces the eval's verdicts for 10 sample pairs.

## Start here

1. Create the repo and WSL2 environment; get `make up` working.
2. Set the Ollama variables, verify container → Ollama reachability (host networking here, ADR-016), run `ollama ps`.
3. Build Phase 1 and test it with the OpenAI SDK and mock Ollama.
4. Only then add tenants and limits (Phase 2).
