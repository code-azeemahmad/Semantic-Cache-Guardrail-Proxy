# Testing

Unit tests come before a module is wired in. Every failure behavior has an integration test. CI uses the mock Ollama because free runners cannot run chat models usefully.

## 1. Test layers

| Layer | Location / tool | Covers | Runs in |
| --- | --- | --- | --- |
| Unit | `proxy/tests/unit`, pytest | Key normalization, eligibility, mismatch guard, breaker transitions, token estimation, replay chunking, injection rules | Pre-commit (fast subset), CI, Stop hook |
| Integration | `proxy/tests/integration`, pytest + testcontainers (Redis, Qdrant, Postgres) + mock Ollama | Lua limiter concurrency, L1/L2 round trips, tenant isolation, fail-open paths, log writer, admin API, streaming and disconnect | CI |
| API contract | OpenAI Python SDK against the app | Stream and non-stream parsing; 429 → `RateLimitError`, 401 → `AuthenticationError` | CI |
| End to end | `proxy/tests/e2e`, `@pytest.mark.e2e`, real Ollama | Real models, fallback, failure drills (stop/start containers) | Local, before tags |
| Evaluation | `eval/` scripts | Threshold quality, latency by cache status | Local ([evaluation.md](evaluation.md)) |
| Load | `loadtest/` k6 | Steady state, overload shedding | Local |
| Security | pip-audit, gitleaks, ruff `S`, PII leak test | Dependencies, secrets, PII persistence, auth bypass, tenant-ID spoofing, malformed JSON, oversized bodies | CI |

Coverage target: 80% on `cache/`, `ratelimit/`, `providers/`, `guardrails/` (pytest-cov, DA-5).

## 2. Commands

| Make target | Equivalent |
| --- | --- |
| `make lint` | `uv run --project proxy ruff format --check . && uv run --project proxy ruff check .` |
| `make typecheck` | `uv run --project proxy mypy --strict proxy/src/gateway` |
| `make test` | `uv run --project proxy pytest proxy/tests/unit -q`. Includes `tests/unit/eval/test_build_dataset.py` (T8.1): seeded QQP sampling is reproducible and order-independent, plus cleaning, hand-written set validation and size floors, and the manifest matching the committed files. It loads `eval/build_dataset.py` by path and needs no network or `eval` group. `cache/test_mismatch.py` adds T8.2 rows for prefix negation, antonyms and paraphrases that must still pass. `test_make_report.py` (T8.3): row lookup, the choice section's margin, the latency placeholder, and that the failures section quotes hand-written pairs and gives QQP rows only as a count (it never reads the QQP files). `test_latency_bench.py` (T8.4): the request plan from paraphrase pairs, percentiles per cache status, the AT-7 verdict at exactly 10x, a miss answered by the fallback classified as `MISS-FALLBACK`, bounded `Retry-After`, a per-run system prompt, and the note's hardware and verdict. Also `test_sweep.py` (T8.2): the sweep's acceptance rule matches production (inclusive threshold, guard, then the verifier only inside the band, anything but YES a miss); rates per group; threshold choice per evaluation.md §3; verifier configurations |
| `make test-int` | `uv run --project proxy pytest proxy/tests/integration -q` (needs Docker; skipped without it). From T6.7: `test_phase6_exit.py` (Phase 6 exit: mock primary 500 → fallback → breaker open → recovery after a shortened cooldown; 30 concurrent with the default limits 1/2 (ADR-020) → 3 served, 27 shed with 503 `overloaded` within 1 s; nonexistent primary on real Ollama → qwen2.5:0.5b, skipped without that model). From T5.7: `test_phase5_exit.py` (Phase 5 exit, pinned to the 66 T5.3 rows of `eval/data/` since T8.1: each labelled eval pair through the whole gateway with real `nomic-embed-text` vectors, forwarded by the mock; skipped without that model: no near-miss served A's answer, paraphrases hit above a floor, the 30 vs 60 days example misses). From T5.6: `test_phase5_isolation.py` (real lifespan with Postgres, Redis and Qdrant: AT-3 on L1 and L2 over 100 prompts with an L2-hit positive control, flush hides L2, 1-second TTL never returned, Qdrant stopped → 200 with added p95 measured, Qdrant paused → MISS within the budget and L2 back after unpause). From T2.4: `test_admin_api.py` (admin routes through the real lifespan, revocation immediate, Redis down during revoke). From T2.3: `test_auth_stores.py` (key lookup on real Redis + Postgres, store outages, revocation). Shared fixtures in `tests/integration/conftest.py` (one Postgres, one Redis and one Qdrant container per session). From T5.2: `test_semantic_qdrant.py` (Qdrant v1.20.3: HNSW and payload indexes incl. `is_tenant`, 768-dim round trip, 3 tenants × 20 prompts isolation, empty system hash and expiry, unreachable server, missing collection). From T2.1: `test_migrations.py` (Postgres 16 via testcontainers: upgrade, server defaults, CHECKs, cascades, downgrade to base, `alembic check` drift), ~1 min |
| `make test-e2e` | `uv run --project proxy pytest -m e2e proxy/tests/e2e` (needs real Ollama with the configured models; skipped if it is down; warms the models first, ~1 min on the CPU laptop). `test_failures.py` (T9.1) also needs Docker: it stops and starts its own Qdrant and Redis containers on fixed ports, and its AT-1 drill adds the Ollama alias `e2e-t91-primary` and removes it. For the store drills it raises `L2_TIMEOUT_MS` to 5000, `TTFT_TIMEOUT_S` to 90 and `GUARD_TIMEOUT_MS` to 2000, and seeds the cache until both layers hold the entry: with memory full, a model left idle is paged out and its next call is slow (first embed ~3 s, first `gemma2:2b` prompt up to ~25 s), and a timed-out L2 lookup or output scan stores nothing (FM-9, FM-10). The AT-1 drill unloads the primary before adding the alias (Ollama loads an alias as a separate model) and loads it again afterwards. ~13 min on the CPU laptop |
| `make load-steady` | `docker run --rm --network host --user $(id -u):$(id -g) -v $PWD/loadtest:/scripts -w /scripts -e API_KEY … grafana/k6:2.4.0 run steady.js` (each setting passed by name with `-e NAME`, so values stay out of the command line) |

| `make load-overload` | Same k6 container, `run overload.js` (T9.2, AT-6); same environment-only settings |

### Steady load (`loadtest/steady.js`, T7.7)

5 VUs for 5 minutes (`VUS`, `DURATION`). 60% of requests repeat one of 12 hot one-sentence prompts, 40% are prompts not asked before in the run (40 topics × 12 phrasings); 30% stream. Every request sets `temperature: 0` so it is cache-eligible, and `max_tokens` 48 so a one-sentence answer finishes (`finish_reason: length` is never cached). Each VU pauses `THINK_S` (15 s) ±25% after a request, and staggers its first one.

`setup()` optionally flushes the tenant's cache (`ADMIN_TOKEN` + `TENANT_ID`), checks `/v1/models`, then asks each hot prompt once so the run starts warm. Those 12 warm-up requests are in Grafana and `/admin/stats` but not in k6's `gw_*` metrics: when comparing, add 12 requests and 12 misses to k6's counts. Thresholds: checks > 99% (200, `X-Request-Id`, `X-Cache`, a complete answer), `http_req_failed` < 1%, shed (429/503) < 1%, `HIT-L1` p95 < 250 ms, `MISS` p95 < 30 s. Output: a compact summary (latency by cache status, hit rate, shed rate) and k6's full data in `loadtest/results/steady-summary.json`; no prompt, answer or key is printed.

Before a run: the models resident in Ollama, loaded directly (`ollama run`, or a request to `:11434`), not through the gateway, whose timeouts cancel a cold load (FM-16); the WSL2 memory and swappiness from [dev-environment.md](dev-environment.md) section 6. The pacing is sized for one CPU model slot (`MAX_INFLIGHT=1`); the shed rates at `THINK_S` 5 (12%) and 10 with a cold cache (1.8%) were measured with the old 16-place, 10 s queue, and ADR-020's 2 places and 6 s shed more. On a faster host, lower `THINK_S` to push more load.

### Overload (`loadtest/overload.js`, T9.2, AT-6)

Ramps 0 → 50 VUs over 60 s, holds 180 s, ramps down over 30 s (`PEAK_VUS`, `RAMP_S`, `HOLD_S`, `DOWN_S`), with a 1 s ±25% pause (`THINK_S`): far beyond one CPU model slot. Every request is distinct, `temperature: 0`, `cache: "bypass"` (each admitted request reaches the model, no embedding competes) and `max_tokens` 8 (`MAX_TOKENS`), so a request served near the end of its 6 s queue wait (`QUEUE_TIMEOUT_S`, ADR-020) still finishes inside 12 s on an idle host (miss p95 5.5 s); 30% stream.

Each response is classified as `served` (200), `rate_limited` (429), `queue_full` (503 within `FAST_MS`, 1 s: the admission or PII queue was full) or `queue_timeout` (503 after waiting in a bounded queue: `QUEUE_TIMEOUT_S` for admission, FM-7, or the PII wait, FM-10b). Thresholds (AT-6 as decided for T9.2: the 1 s rule applies to refusals that do not wait; a request that waited out its queue is allowed and counted): no status other than 200/429/503 and no connection error; every 429/503 has an integer `Retry-After` ≥ 1; every `rate_limited` within 1 s; every request within 12 s (`MAX_LATENCY_MS`); at least one `queue_full` (positive control: a run shed only by the rate limiter tested the wrong layer, so the tenant needs `rpm`/`burst` above the offered load, e.g. 100000/10000); checks > 99% (a 200 is a complete answer). With `METRICS_TOKEN` set, a second scenario scrapes `process_resident_memory_bytes` every 10 s and fails if RSS during the hold grows more than 64 MB (`MEM_GROWTH_MB`) above its first sample at the peak. Output: latency per outcome, shed rate, RSS, and k6's full data in `loadtest/results/overload-summary.json`; no prompt, answer or key is printed.

Before a run: the models resident and fast in Ollama (a 48-token answer at full speed, dev-environment.md §6), the dev stores and `make dev` running.

## 3. Mock Ollama (`tests/fakes/mock_ollama.py`)

Built in Phase 1. Supports scripted chunks, per-chunk delays, error injection (500, overloaded 503, malformed JSON, timeout before first token, mid-stream drop), and an **open-stream counter** so disconnect tests can assert upstream streams drop to 0 within 1 s. Implements `/v1/chat/completions` (streaming with usage chunk) and `/api/embed`.

- `MockOllama` holds a `Script` (`chunks`, `first_delay_s`, `chunk_delay_s`, `failure` = `http_500` / `overloaded_503` / `malformed_json` / `truncate` (no `[DONE]`) / `drop` (connection aborted), `finish_reason`, `usage`); a timeout before the first token is `first_delay_s` above the client's read timeout. It records the payloads it received (`chat_requests`, `embed_requests`), serves `/api/tags` for health checks, and returns deterministic unit vectors from `/api/embed`.
- It runs on a real loopback socket (`async with mock.serve() as url`, uvicorn in-process on a free port), because httpx's `ASGITransport` buffers whole responses and never delivers a disconnect. `serve_app(app, lifespan="on")` runs the gateway the same way, so `tests/unit/api/test_gateway_over_mock_ollama.py` drives OpenAI SDK → gateway → real `OllamaProvider` → mock over TCP, including real client hang-ups (`await mock.wait_until_no_open_streams(1.0)`). Both are in-process and need no Docker, so they run with the unit tests.

## 4. Phase exit tests (from the plan)

| Phase | Test |
| --- | --- |
| 0 | Fresh clone: `make up && make test`, CI green |
| 1 | OpenAI SDK streams against real Ollama and mock; disconnect → mock open streams 0 within 1 s |
| 2 | 50 parallel requests, burst 10 → exactly 10 successes over 20 consecutive runs; revocation immediate |
| 3 | 60-prompt table test (30 PII, 30 clean, 15 injection; DA-7); PII recall ≥ 90% for emails, phones, cards; guardrail p95 < 80 ms (unit test on the table; load: `eval/guard_bench.py`); no raw PII in captured logs |
| 4 | Second identical request `HIT-L1` p95 < 15 ms (gateway as its own process, Redis reached directly; judged on the median p95 of 5 runs and recorded in progress.md, the test asserts only a 50 ms regression ceiling); whitespace variants match; different `max_tokens` or system prompt does not; interrupted mock stream never cached; replay parses in SDK (`tests/integration/test_phase4_exit.py`) |
| 5 | Paraphrases hit, near-misses miss (40 mismatch unit cases); tenant B MISS on A's prompt (L1 and L2); 1-second TTL entry never returned; stopped Qdrant still 200 |
| 6 | Every breaker transition unit-tested; mock primary 500 → fallback → back after cooldown; 30 concurrent with limits 1/16 → 17 served, 13 quickly rejected (since ADR-020 the defaults are 1/2: 3 served, 27 rejected); real Ollama with nonexistent primary name routes to qwen2.5:0.5b (`ollama stop` is not a valid test) |
| 7 | 5-min `steady.js`: consistent numbers in Grafana and `/admin/stats`; killed Postgres does not slow requests (at the T7.8 exit auth kept working only until each key's cache entry expired, at most 5 min; ADR-017 removed that limit: stale entries are served for up to 1 h; FM-3) |
| 8 | Near-miss wrong-hit ≤ 2% at chosen threshold; hit rate stated; sweep reproduces with same seed |
| 9 | All ten acceptance tests pass |
| 11 | Playground reproduces eval verdicts for 10 sample pairs |

## 5. Acceptance tests

Results (numbers, screenshots) are recorded in [failure-modes.md](failure-modes.md#drill-results).

| # | Scenario | Pass criteria | Test location |
| --- | --- | --- | --- |
| AT-1 | Primary model fails | Breaker opens within 20 requests; answers from `FALLBACK_MODEL` (qwen2.5:0.5b); traffic returns to primary after recovery | integration + e2e |
| AT-2 | Qdrant stopped | All requests succeed with MISS or HIT-L1; added p95 < 300 ms | integration `test_phase5_isolation.py` (T5.6); e2e `test_failures.py` |
| AT-3 | Tenant isolation | Tenant B never gets tenant A's answer on L1 or L2 over 100 randomized prompts | integration (`make test-int`, local: CI runs only `make test`) |
| AT-4 | PII handling | Model receives placeholders; Redis, Qdrant, Postgres and logs contain no raw values | unit log scan (`test_pii_never_logged.py`, CI) + integration store scan (`test_at4_pii_stores.py`, local) |
| AT-5 | Interrupted stream | Upstream closed within 1 s; nothing written to L1 or L2 | unit (`test_disconnect.py`, CI) + integration (`test_phase4_exit.py`, local) |
| AT-6 | Overload | k6 at 50 VUs: excess gets 429/503 + `Retry-After` within 1 s; no request > 12 s; memory flat | `loadtest/overload.js` |
| AT-7 | Latency | p50/p95 for HIT-L1, HIT-L2, MISS from 200 requests; L2 hit p95 ≥ 10x faster than miss p95 | `eval/latency_bench.py` |
| AT-8 | Rate limit correctness | 50 parallel requests, burst 10 → exactly 10 successes, every run | integration (`make test-int`, local: CI runs only `make test`) |
| AT-9 | Near-miss protection | Wrong-hit ≤ 2% on near-misses at chosen threshold | `eval/sweep.py` |
| AT-10 | Redis stopped | Served under degraded limits; recovery without restart | e2e `test_failures.py` |

Also: expired entries are never returned; a changed system prompt does not reuse an old answer; invalid or revoked keys return 401.

## 6. Per-phase routine

1. Unit tests pass. 2. Integration test passes. 3. One manual request with the OpenAI SDK against real Ollama, checking headers. 4. Grafana shows the expected change (from Phase 7). 5. `design.md` updated if the pipeline changed.

## 7. CI (`.github/workflows/ci.yml`)

- On PRs: `uv sync`, ruff, mypy, unit + integration tests (service containers / testcontainers, mock Ollama), pip-audit, gitleaks. Integration, audits added in Phase 10; lint + unit from Phase 0.
- On tags: build and push image to GitHub Container Registry.
- No self-hosted runners.
