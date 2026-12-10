# Product Requirements: Semantic Cache & Guardrail Proxy

Source: merged implementation plan, Dec 10, 2026. Detailed requirement IDs live in [requirements.md](requirements.md); this document states the product intent.

## 1. Problem

Apps that call local LLMs through Ollama get no authentication, no per-app limits, no PII or injection controls, no caching of repeated questions, and no protection when a model fails or the GPU is saturated. Each app re-implements these badly or not at all.

## 2. Product

An OpenAI-compatible gateway in front of local Ollama. A client app changes only its `base_url` and API key, and every chat request gets authentication, limits, safety checks, caching, failover and metrics.

## 3. Users

| User | Need |
| --- | --- |
| **Client app developer** (tenant) | Drop-in OpenAI SDK compatibility, predictable latency, clear errors and headers |
| **Operator / admin** (the project owner) | Create tenants and keys, set policies, flush caches, see hit rates, latency, guardrail events and breaker state |
| **Reviewer** (recruiter, interviewer, peer) | Credible, reproducible evidence: eval chart, failure tests, latency table |

The admin interface is an administrative tool, not a public multi-user SaaS product.

## 4. Goals and success metrics

| Goal | Metric (starting target, tuned on real hardware) |
| --- | --- |
| Drop-in compatibility | Any OpenAI SDK works by changing only `base_url` and key, streaming and not |
| Low gateway overhead | < 60 ms p95 added before the model call on a miss |
| Fast cache hits | L1 < 15 ms p95; L2 < 150 ms p95; L2 hit p95 ≥ 10x faster than miss p95 |
| Safe semantic cache | Wrong-hit rate ≤ 2% on the labeled near-miss set at the chosen threshold |
| Tenant isolation | Zero cross-tenant hits, by construction and by test |
| Privacy | Raw PII never written to Redis, Qdrant, Postgres or logs |
| Graceful overload | Shed with 429/503 + `Retry-After` within 1 s |
| Graceful degradation | Uncached service when Qdrant is down; fallback model when primary fails |

## 5. Scope

**MVP (v0.1.0, Phases 0–6):** OpenAI-compatible chat with streaming and disconnect handling; tenants, hashed keys, admin API; rate limit and budget; PII, injection, length and banned-pattern guards; L1 and L2 cache with mismatch guard and isolation; breaker, fallback, concurrency limiter, load shedding; output checks; fail-open Qdrant, degraded Redis.

**V1 (v1.0.0, Phases 7–10):** metrics, Grafana and alerts, request log, scheduler, eval report and threshold, failure and load tests, public deployment, CI, docs and ADRs.

**V1.1 (Phase 11):** Next.js admin UI with threshold playground; optional verifier if the eval supports it.

**Future:** phi4-mini injection classifier, shared breaker state in Redis, cache warming, multi-turn caching, RAG demo client, multiple Ollama nodes.

## 6. Explicitly out of scope (first version)

Celery or any broker; Kubernetes or Terraform; a custom dashboard login system; multi-turn or tool-call caching; caching PII prompts; LLM guards in the request path; embeddings passthrough; billing; a guardrail plugin system; multiple proxy replicas; images or other non-text input; financial-savings claims.

## 7. Positioning and honesty

- Describe it as "a gateway with privacy and safety controls", never as guaranteed safety.
- The fallback covers model-level failures, not Ollama being down.
- Report latency and GPU load, not dollar savings.

## 8. Definition of Done (v1.0.0)

- [ ] Any OpenAI SDK works against the gateway by changing only `base_url` and key, streaming and not
- [ ] All ten acceptance tests pass and are documented with numbers ([testing.md](testing.md))
- [ ] Evaluation report with hit-rate vs wrong-hit-rate chart, chosen threshold and justification
- [ ] Latency table for HIT-L1, HIT-L2 and MISS (p50, p95) with hardware listed
- [ ] Grafana dashboard and alerts working; request log queryable
- [ ] CI green on main: lint, types, unit, integration, audits
- [ ] Public HTTPS endpoint running, or a recorded demo if the PC cannot stay on
- [ ] Backups run and one restore tested; security checklist complete ([security.md](security.md))
- [ ] README lets a stranger run it locally in under 10 minutes; design doc, ADRs and runbook present
- [ ] Resume line filled with real numbers:
  > Built an OpenAI-compatible LLM gateway over Ollama (FastAPI, Redis, Qdrant, PostgreSQL) with semantic caching, PII and injection guardrails, atomic Redis rate limiting and a circuit breaker with model fallback; achieved __% hit rate at __% wrong-hit rate, cutting p95 latency by __% on repeated traffic, with tenant-isolated caches.
