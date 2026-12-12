# Architecture

High-level structure: what runs where and how the parts talk. Step-by-step behavior is in [design.md](design.md); data layouts in [database.md](database.md).

## 1. System context

```
                  +----------------- Windows 11 laptop > WSL2 Ubuntu (CPU only, ADR-016) -----------------+
                  |                                                                                       |
 OpenAI SDK  ---> | cloudflared --(only /v1/*)--> proxy (FastAPI, 1 uvicorn worker) --http--> Ollama       |
 clients          |   (deploy only)                 |   |    |                       127.0.0.1            |
                  |                                 |   |    +--> Qdrant (L2 cache)      :11434 (systemd) |
 Admin (curl /    |                                 |   +-------> Redis (limits, L1,                       |
 V1.1 UI) ------> |  (LAN / Cloudflare Access only) |             key cache)                               |
                  |                                 +-----------> Postgres (tenants, keys,                 |
                  |                                     async      policies, request log)                  |
                  |  scheduler (same image) --> Qdrant, Postgres                                           |
                  |  Prometheus --scrape /metrics--> proxy;  Grafana --> Prometheus                        |
                  +------------ Docker Engine in the same distro holds everything except Ollama -------------+
```

## 2. Components

| Component | Runs where | Responsibility |
| --- | --- | --- |
| Proxy (FastAPI, 1 uvicorn worker) | Docker | Auth, limits, guardrails, cache, routing, streaming, metrics, admin API |
| Ollama | WSL2 systemd service, CPU ([ADR-016](decisions/ADR-016-ollama-and-docker-in-wsl2.md)) | Chat models and embeddings at `127.0.0.1:11434` (containers reach it with host networking) |
| Redis 7 | Docker | Rate buckets, budgets, L1 exact cache, API-key lookup cache |
| Qdrant (≥ 1.11, pinned) | Docker | L2 semantic cache |
| PostgreSQL 16 | Docker | Tenants, keys, policies, request log |
| migrate (same image) | Docker, one-off | `alembic upgrade head` before the proxy starts |
| Scheduler (same image) | Docker | Delete expired Qdrant points every 15 min, prune request rows > 30 days daily |
| Prometheus, Grafana | Docker | Metrics storage, dashboard, alerts |
| Next.js admin UI (V1.1) | Docker | Request log and playground, via the admin API only |
| Cloudflare Tunnel (deploy) | Docker | Public HTTPS without opening router ports |

One proxy image, three commands: `uvicorn gateway.main:app --workers 1`, `python -m gateway.scheduler.run`, `alembic upgrade head`.

## 3. Request path (summary)

```
auth -> policy -> rate limit + budget (one Redis Lua call)
-> input guardrails (Presidio in thread, injection, length, banned; 300 ms budget)
-> eligibility -> L1 Redis -> L2 Qdrant (250 ms budget, + mismatch guard, optional verifier)
-> concurrency limiter (semaphore + bounded queue) -> router (breaker: primary / fallback)
-> Ollama (always stream upstream) -> relay to client -> output checks
-> cache write (L1 + L2) -> budget reconcile -> metrics + async log row
```

Nothing in the request path waits on Postgres: auth uses the Redis key cache first, and log rows go to an in-process queue drained in batches.

## 4. Process model

- **One uvicorn worker** ([ADR-001](decisions/ADR-001-single-uvicorn-worker.md)). The GPU is the bottleneck; one process makes the concurrency semaphore and the circuit breakers global without coordination.
- **No broker or Celery** ([ADR-003](decisions/ADR-003-no-celery.md)). Background work is an in-process async batch log writer plus a separate scheduler container.
- Blocking work (Presidio/spaCy) runs in a thread pool so the event loop never blocks.
- One shared `httpx.AsyncClient`, one `redis.asyncio` client and one `AsyncQdrantClient`, created in the app lifespan.

## 5. Internal module boundaries

| Boundary | Rule |
| --- | --- |
| `pipeline/orchestrator.py` | The only module that knows step order |
| Pure logic: `cache/keys.py`, `cache/mismatch.py`, `providers/breaker.py`, `pipeline/eligibility.py` | No I/O; time passed in |
| `cache/semantic.py` | The only importer of `qdrant_client`; every function requires `tenant_id` |
| `providers/` | Router depends on a `ModelProvider` interface (`chat`, `stream_chat`, `health_check`), never on Ollama specifics |
| Breaker state | Behind a replaceable state interface so Redis-shared state can be added later (Future) |

Full layout: [folder-structure.md](folder-structure.md).

## 6. Degradation design

| Dependency down | Mode |
| --- | --- |
| Qdrant | Fail open: skip L2, `X-Cache: BYPASS` |
| Redis | Degraded: in-memory conservative limiter, skip L1 and budgets, key lookup from Postgres ([ADR-006](decisions/ADR-006-redis-degraded-mode.md)) |
| Postgres | Auth from Redis key cache only; log queue buffers 10,000 rows then drops oldest |
| Primary model | Breaker opens, fallback model serves |
| Both models / Ollama | 503 + `Retry-After`; cache hits still served |

Complete table and drill results: [failure-modes.md](failure-modes.md).

## 7. Network exposure

- Public (via tunnel, deploy only): `/v1/*` on the API hostname; Grafana behind Cloudflare Access.
- Never public: `/admin/*`, `/metrics`, `/readyz`, Ollama, Redis, Qdrant, Postgres. No published host ports for stores in production.
- Ollama listens on `127.0.0.1` only (WSL2 loopback); containers that need it use host networking, so it never binds `0.0.0.0` (ADR-016).

## 8. Related decisions

[ADR-001](decisions/ADR-001-single-uvicorn-worker.md) one worker · [ADR-002](decisions/ADR-002-ollama-on-host.md) Ollama on host · [ADR-003](decisions/ADR-003-no-celery.md) no Celery · [ADR-004](decisions/ADR-004-single-turn-caching-only.md) single-turn caching · [ADR-005](decisions/ADR-005-never-cache-pii.md) no PII caching · [ADR-006](decisions/ADR-006-redis-degraded-mode.md) Redis degraded mode · [ADR-007](decisions/ADR-007-similarity-threshold.md) threshold · [ADR-008](decisions/ADR-008-qdrant-over-pgvector.md) Qdrant over pgvector
