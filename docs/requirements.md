# Requirements

Confirmed requirements are kept visibly separate from assumptions. Status values come from the plan: **Confirmed**, **Added** (needed to operate or integrate), **Proposed** (optional), **Future**.

## Functional requirements

| ID | Requirement | Status | Release | Phase |
| --- | --- | --- | --- | --- |
| F1 | `POST /v1/chat/completions`, OpenAI-compatible, streaming and non-streaming | Confirmed | MVP | 1 |
| F2 | `GET /v1/models` so SDKs and tools can list models | Added (SDKs call it) | MVP | 1 |
| F3 | Per-tenant API keys, stored hashed | Confirmed | MVP | 2 |
| F4 | Token-bucket rate limit and daily token budget per tenant | Confirmed | MVP | 2 |
| F5 | Input guardrails: PII (detect, redact or block), injection heuristics, length, banned patterns | Confirmed | MVP | 3 |
| F6 | L1 exact cache (Redis) and L2 semantic cache (Qdrant), tenant-isolated, with TTL | Confirmed | MVP | 4–5 |
| F7 | Mismatch guard on semantic hits (numbers, negations, entities) | Confirmed | MVP | 5 |
| F8 | Borderline-match verification with a small model | Proposed, optional, off by default | V1.1 (if eval supports) | 5 (code), 8 (decision) |
| F9 | Circuit breaker with fallback model; concurrency limiter with bounded queue | Confirmed | MVP | 6 |
| F10 | Output checks and cache-write eligibility; never cache partial streams | Confirmed | MVP | 4, 6 |
| F11 | Cancel upstream generation when the client disconnects | Confirmed | MVP | 1 |
| F12 | Prometheus metrics, Grafana dashboard, per-request log in Postgres | Confirmed | V1 | 7 |
| F13 | Admin API: tenants, keys, policies, per-tenant cache flush | Added (needed to operate it) | MVP | 2 (stats/requests in 7) |
| F14 | Evaluation harness with threshold sweep and report | Confirmed | V1 | 8 |
| F15 | Next.js admin UI: request log, hit rate, guardrail events, threshold playground | Proposed | V1.1 | 11 |
| F16 | LLM-based guard, shared breaker state, cache warming, multi-turn caching, RAG demo | Future | Future | — |

## Non-functional requirements

Starting targets, measured on the real hardware and then adjusted.

| ID | Area | Target | Verified by |
| --- | --- | --- | --- |
| N1 | Overhead on a miss | < 60 ms p95 added before the model call | Latency bench (Phase 8) |
| N2 | L1 exact hit | < 15 ms p95 end to end | Phase 4 exit, AT-7 |
| N3 | L2 semantic hit | < 150 ms p95 (embedding + vector search) | AT-7 |
| N4 | Wrong-hit rate | ≤ 2% on labeled near-miss set at chosen threshold | AT-9 |
| N5 | Tenant isolation | Zero cross-tenant hits, by construction | AT-3 |
| N6 | PII | Raw PII (structured identifiers, [ADR-011](decisions/ADR-011-structured-pii-only.md)) never written to Redis, Qdrant, Postgres or logs | AT-4 |
| N7 | Overload | Sheds with 429 or 503 + `Retry-After` within 1 s | AT-6 |
| N8 | Degradation | Uncached service when Qdrant is down; fallback when primary fails | AT-1, AT-2, AT-10 |
| N9 | Prompt size | Reject prompts above ~3,000 tokens with 400 (`OLLAMA_CONTEXT_LENGTH=4096`, CPU memory limit) | Unit + API test |
| N10 | Guardrail latency | p95 guardrail time < 80 ms; overall guard timeout 300 ms | Phase 3 exit |
| N11 | Type safety | `mypy --strict` on `src/gateway` | CI |
| N12 | Coverage | 80% on `cache/`, `ratelimit/`, `providers/`, `guardrails/` | CI |
| N13 | Operability | Stranger runs it locally in < 10 minutes | README review |

## Assumptions from the plan

1. Ollama stays outside the Compose stack (the plan put it natively on Windows; on the development machine it runs as a systemd service inside WSL2, on CPU: [ADR-016](decisions/ADR-016-ollama-and-docker-in-wsl2.md)).
2. The proxy and supporting services run with Docker Compose (Docker Engine inside the WSL2 distro, ADR-016; the plan assumed Docker Desktop).
3. Single machine, single Ollama server.
4. The dashboard is an administrative interface, not a public multi-user SaaS product.
5. Only single-turn chat requests (one user message plus an optional system message) are eligible for caching.
6. English-only PII and injection detection (Presidio's default spaCy model is English).
7. Text only: no images, no tool-call caching, no embeddings passthrough in the MVP.
8. About 15 GB free disk; GitHub is used.

## Documentation-set assumptions (added while writing these docs)

These fill gaps or reconcile small conflicts in the plan. Each one is a working choice that the matching open decision in [decisions/README.md](decisions/README.md#open-decisions) can overturn.

| ID | Assumption | Why |
| --- | --- | --- |
| DA-1 | Release lines follow the roadmap: Grafana/metrics ship in **V1 (Phase 7)**, Next.js UI in **V1.1 (Phase 11)**. | The plan's decision table says "Grafana in MVP, Next.js in V1"; its roadmap and release table say otherwise. The roadmap is more detailed. (OD-1) |
| DA-2 | Two TTL columns in `policies`: `exact_ttl_seconds` (default 3600) and `semantic_ttl_seconds` (default 86400), replacing the single `cache_ttl_seconds`. | Plan gives L1 1 h / L2 24 h defaults but only one column. (OD-2) |
| DA-3 | `policies.output_mode` (`streaming` or `buffered`, default `streaming`). | Plan defines two output policies but no column or default. (OD-3) |
| DA-4 | The repo is public on GitHub. | Plan's $0 CI/GHCR costs and "no self-hosted runner for a public repo" imply it. (OD-4) |
| DA-5 | `pytest-cov` is added to dev dependencies. | Needed to enforce the 80% coverage target. |
| DA-6 | Claude Code runs inside WSL2 in the repo root; hooks are bash and use `python3` (present in Ubuntu) to parse JSON. | Plan's workflow is WSL2-first. |
| DA-7 | Phase 3's "60-prompt" test is 30 PII + 30 clean prompts, with 15 of them also carrying injection patterns. | Plan wording is ambiguous. |
| DA-8 | Makefile targets: `up`, `down`, `dev`, `migrate`, `test`, `test-int`, `test-e2e`, `lint`, `typecheck`, `obs-up`, `eval`, `bench`, `load-steady`, `load-overload`, `backup`. | Docs and hooks need stable names. See [dev-environment.md](dev-environment.md#make-targets). |
