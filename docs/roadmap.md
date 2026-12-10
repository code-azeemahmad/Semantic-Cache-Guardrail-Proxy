# Roadmap

About 16 focused working days to v1.0.0 (realistically 4 to 5 weeks part-time). The usable MVP ends with Phase 6. Every phase ends with something demoable. Guardrails come before caching because cache eligibility depends on the PII result; CI starts in Phase 0. Per-phase work and exit criteria: [implementation-plan.md](implementation-plan.md). Task tracking: [../project-management/tasks.md](../project-management/tasks.md).

## Releases

| Release | Tag | Scope | Phases | Effort |
| --- | --- | --- | --- | --- |
| MVP | v0.1.0 | OpenAI-compatible chat with streaming and disconnect handling; tenants, hashed keys, admin API; rate limit and budget; PII, injection, length, banned-pattern guards; L1 + L2 cache with mismatch guard and isolation; breaker, fallback, concurrency limiter, load shedding; output checks; fail-open Qdrant, degraded Redis | 0–6 | 10.5 days |
| V1 | v1.0.0 | Metrics, Grafana and alerts, request log, scheduler, eval report and threshold, failure and load tests, public deployment, CI, docs and ADRs | 7–10 | 5.5 days |
| V1.1 | v1.1.0 | Next.js admin UI with playground; optional verifier if the eval supports it | 11 | 2–3 days |
| Future | — | phi4-mini classifier, Redis-shared breaker (only with > 1 process), cache warming, multi-turn caching, RAG demo client, multiple Ollama nodes | — | — |

## Phases

| Phase | Name | Days | Demo at the end |
| --- | --- | --- | --- |
| 0 | Foundation | 0.5 | Fresh clone runs `make up && make test`; CI green |
| 1 | Passthrough proxy with streaming | 1.5 | OpenAI SDK streams through the proxy; disconnect cancels upstream |
| 2 | Tenants, keys, rate limits, budgets | 2 | Keys via admin API; exactly-10-of-50 burst test |
| 3 | Input guardrails | 1.5 | PII redacted before the model; injection flagged |
| 4 | Exact-match cache L1 | 1 | Second identical request is `HIT-L1` < 15 ms |
| 5 | Semantic cache L2 + mismatch guard | 2 | Paraphrase hits, "30 vs 60 days" misses; tenant isolation |
| 6 | Reliability and output checks (**MVP, v0.1.0**) | 2 | Primary failure routes to fallback; overload sheds |
| 7 | Observability | 1.5 | Grafana dashboard live under steady load |
| 8 | Evaluation harness | 1.5 | Hit vs wrong-hit chart; threshold chosen |
| 9 | Failure and load tests | 1 | All ten acceptance tests pass |
| 10 | Deployment, hardening, docs (**v1.0.0**) | 1.5 | Public HTTPS endpoint; DoD met |
| 11 | Next.js admin UI (**V1.1**) | 2–3 | Playground reproduces eval verdicts |

## Effort split (guide)

Core gateway 15% · caching 25% · guardrails 15% · reliability 15% · evaluation and testing 15% · monitoring and dashboard 10% · deployment and docs 5%.

## Sequencing rules

1. Do not touch Redis caching, Qdrant, the dashboard or Grafana before the Phase 1 passthrough is solid.
2. Guardrails (3) before caching (4–5).
3. Threshold ADR-007 is finalized only after Phase 8.
4. Next.js waits for V1.1; scope creep is a high risk.

## Major risks

| Risk | Severity | Mitigation |
| --- | --- | --- |
| Semantic wrong hits | Critical | Mismatch guard, eval-chosen threshold, low default TTL, per-tenant flush, `cache=bypass` |
| Cross-tenant leakage | Critical | Mandatory tenant filters, isolation tests |
| PII leakage | Critical | Never cache PII requests; no prompt logging; leak test |
| Streaming vs strict output validation | High | Distinct buffered and streaming modes; cache write only after `finish_reason=stop` |
| GPU overload | High | Semaphore, bounded queue, load shedding |
| Scope creep | High | MVP/V1 lines; Next.js deferred |
| CPU RAM pressure (3.6 GB WSL VM) | High | Small fallback, `OLLAMA_NUM_PARALLEL=1`, context 4096; check `journalctl -u ollama` for OOM after model changes |
| Ollama context (4096) | Medium | `OLLAMA_CONTEXT_LENGTH=4096` and proxy prompt limit ~3,000 tokens |
| Presidio latency and memory | Medium | Thread pool, timeout, measure p95 |
| Lua script bugs | Medium | Concurrency and boundary tests |
