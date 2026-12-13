# Semantic Cache & Guardrail Proxy

An OpenAI-compatible LLM gateway in front of local [Ollama](https://ollama.com). Client apps change only their `base_url` and API key; every chat request then gets tenant authentication, rate limits and token budgets, PII and prompt-injection guardrails, a two-layer cache (exact match in Redis, semantic match in Qdrant with a mismatch guard), a circuit breaker with model fallback, load shedding, and metrics.

> **Status:** v0.1.0 (MVP, Phases 0–6): auth, limits, guardrails, L1 + L2 cache, fallback and load shedding. Phase 7 (observability) exit passed 2026-12-12: metrics, request log, scheduler, Prometheus + Grafana dashboard and alerts, admin request log and stats. Phase 8 (evaluation) exit passed 2026-12-13: similarity threshold 0.90 hits 39.8% of duplicate questions with 1.1% wrong hits on near-misses, and an L2 hit's p95 is 19x faster than a miss (see Results). Next: Phase 9 (failure and load tests). See [`project-management/progress.md`](project-management/progress.md) and [`project-management/changelog.md`](project-management/changelog.md).

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="sk-...")
resp = client.chat.completions.create(
    model="default",  # gemma2:2b, falls back to qwen2.5:0.5b
    messages=[{"role": "user", "content": "Explain semantic caching."}],
    stream=True,
)
```

Response headers tell you what happened: `X-Cache: HIT-L1 | HIT-L2 | MISS | BYPASS | INELIGIBLE`, `X-Model-Used`, `X-Guardrail`, `X-Request-Id`, `X-RateLimit-Remaining`.

## Why build it

LiteLLM, Portkey and GPTCache each cover parts of this. This project's value is the measurement: a hit-rate versus wrong-hit-rate chart, ten documented failure and acceptance tests, and a latency table by cache status. It does **not** claim cost savings from local inference; it reports latency and GPU load.

## Architecture at a glance

```
Client (OpenAI SDK) -> FastAPI proxy (1 worker)
   auth -> policy -> rate limit + budget (Redis Lua)
   -> input guardrails (Presidio, injection, limits)
   -> eligibility -> L1 Redis -> L2 Qdrant (+ mismatch guard)
   -> concurrency limiter -> router (primary/fallback, breaker)
   -> Ollama -> output checks -> cache write -> metrics + log
```

Details: [`docs/architecture.md`](docs/architecture.md) and [`docs/design.md`](docs/design.md).

## Run it locally (target: under 10 minutes)

Prerequisites: Windows 11 + WSL2 Ubuntu with Docker Engine installed inside the distro (not Docker Desktop; [ADR-016](docs/decisions/ADR-016-ollama-and-docker-in-wsl2.md)), Ollama running in WSL2 (systemd service, CPU) with `gemma2:2b`, `qwen2.5:0.5b` and `nomic-embed-text` pulled, `uv`, `make`. Full setup, including the Ollama environment variables: [`docs/dev-environment.md`](docs/dev-environment.md).

```bash
git clone <repo> ~/semantic-gateway && cd ~/semantic-gateway   # inside WSL2, not /mnt/c
cp .env.example .env            # fill ADMIN_TOKEN, API_KEY_PEPPER, passwords
make up                         # Redis, Qdrant, Postgres (+ migrate)
make dev                        # proxy with uvicorn --reload on :8000
uv run --project proxy python scripts/seed.py      # demo tenant
uv run --project proxy python scripts/create_key.py --tenant demo   # prints sk-... once
make test
```

## Results

From Phase 8 ([`eval/report/report.md`](eval/report/report.md), [ADR-007](docs/decisions/ADR-007-similarity-threshold.md); method in [`docs/evaluation.md`](docs/evaluation.md)). Reproduce with `make eval` and `make bench`.

| Metric | Value |
| --- | --- |
| Similarity threshold (default) | 0.90, mismatch guard on, verifier off (the ≤ 2% rule alone would pick 0.88; 0.90 keeps a margin) |
| Hit rate at threshold | 39.8% of 1,000 QQP duplicates; 62.9% of 62 hand-written paraphrases |
| Wrong-hit rate on near-miss set (target ≤ 2%) | 1.1% (2/180); the guard removes 87 of the 89 near-miss hits the threshold alone would serve |
| Wrong-hit rate on QQP non-duplicates | 8.2% (noisy labels: many are related questions with the same answer) |
| p50 / p95 latency HIT-L1 | 26 / 64 ms |
| p50 / p95 latency HIT-L2 | 216 / 288 ms |
| p50 / p95 latency MISS | 3,054 / 5,465 ms (an L2 hit's p95 is 19x faster: AT-7 passes) |
| Hardware | Intel i7-1355U laptop, Windows 11; Ollama 0.40.17 on CPU inside WSL2 with 5.8 GiB (see [dev-environment.md](docs/dev-environment.md)); gemma2:2b, nomic-embed-text |

## Documentation

| Doc | Purpose |
| --- | --- |
| [CLAUDE.md](CLAUDE.md) | Rules and doc index for Claude Code |
| [docs/PRD.md](docs/PRD.md) | Problem, users, scope, success metrics |
| [docs/requirements.md](docs/requirements.md) | Functional/non-functional requirements, assumptions |
| [docs/architecture.md](docs/architecture.md) | Components, topology, data flow |
| [docs/design.md](docs/design.md) | Pipeline, cache decision, breaker, streaming |
| [docs/api.md](docs/api.md) | Public, admin and ops endpoints, errors |
| [docs/database.md](docs/database.md) | Postgres, Redis keys, Qdrant collection |
| [docs/security.md](docs/security.md) | Threat model, keys, isolation, PII, checklist |
| [docs/tech-stack.md](docs/tech-stack.md) | Models, libraries, version pins |
| [docs/testing.md](docs/testing.md) | Test layers, acceptance tests, CI |
| [docs/evaluation.md](docs/evaluation.md) | Threshold sweep and latency benchmark |
| [docs/roadmap.md](docs/roadmap.md) | Releases and phases |
| [docs/implementation-plan.md](docs/implementation-plan.md) | Per-phase work and exit criteria |
| [docs/coding-standards.md](docs/coding-standards.md) | Code, typing, errors, logging, git |
| [docs/folder-structure.md](docs/folder-structure.md) | Repo layout and module rules |
| [docs/dev-environment.md](docs/dev-environment.md) | WSL2, Docker Engine and Ollama inside the distro (CPU), memory settings |
| [docs/deployment.md](docs/deployment.md) | Environments, containers, tunnel, costs |
| [docs/failure-modes.md](docs/failure-modes.md) | Failure behavior and drill results |
| [docs/runbook.md](docs/runbook.md) | Operating procedures |
| [docs/decisions/](docs/decisions/) | ADRs and open decisions |

## Honest limits

- The fallback model protects against model-level failures (load errors, timeouts, OOM), not against Ollama itself being down. If Ollama is down the proxy returns 503 and still serves cache hits.
- Heuristic injection detection and automated PII detection reduce risk; they do not guarantee safety. This is a gateway with privacy and safety controls, not a safety guarantee.
- Cached answers can be stale until TTL expiry or a tenant cache flush.
- On this CPU the 250 ms L2 budget is tight: in the latency bench 28% of semantic lookups ran out of time and became misses, so live L2 hit rates are below the sweep's (open decision OD-13).
- PII and injection detection are English-only.

## License

_TBD (see open decisions in [`docs/decisions/README.md`](docs/decisions/README.md))._
