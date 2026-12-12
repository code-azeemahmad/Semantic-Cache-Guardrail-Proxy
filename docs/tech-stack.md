# Technology stack

Pin exact versions when Phase 0 starts, from the official docs listed at the end. Record the pins here and in `uv.lock` / Compose.

## 1. Models (Ollama in WSL2, CPU; ADR-016)

| Role | Model | Notes |
| --- | --- | --- |
| Primary chat | `gemma2:2b` | Chosen 2026-12-10 for the CPU-only dev laptop (WSL2, 3.6 GB): the largest model that stays resident next to the fallback and the embedder. Measured with all three loaded, after warm-up: ~1.4 s TTFT, ~7 tok/s. llama3.2:3b (2.4 GB) and qwen2.5:3b thrash swap in that set (llama3.2:3b: 1.4-2.2 tok/s, 5-16 s TTFT). 8k context (Ollama set to 4096). A starting assignment, not a claim it is best |
| Fallback chat | `qwen2.5:0.5b` | Small enough to stay resident next to the primary on CPU (464 MiB; warm TTFT 0.05 s alone, ~0.6 s in the working set). A different family from the primary, so it also covers model-specific failures |
| Embeddings | `nomic-embed-text` | 768 dims (`EMBED_DIM`, checked on every vector); `search_query: ` prefix for stored and incoming prompts. Warm `/api/embed` p50 ~50 ms, p95 63–108 ms with the chat working set loaded (2026-12-11) |
| Verifier (optional) | `qwen2.5:0.5b` | Off by default; only if the eval supports it |
| V1 injection classifier (optional, Future) | `phi4-mini` | Flagged requests only, never in the main path in v1 |
| Spare benchmark | `gemma2:2b` | 8k context, no advantage |

Memory (CPU, WSL2 VM 3.6 GB shared with Redis/Qdrant/Postgres): qwen2.5:3b ~2.2 GB + qwen2.5:0.5b ~0.4 GB + nomic-embed-text ~0.4 GB at `OLLAMA_CONTEXT_LENGTH=4096`, `OLLAMA_NUM_PARALLEL=1`. Two 3B chat models resident were OOM-killed (progress.md, 2026-12-10). Check `ollama ps` and `journalctl -u ollama` for OOM after model changes; measure, do not assume.

Model names are configured only through `PRIMARY_MODEL`, `FALLBACK_MODEL`, `EMBED_MODEL`, `VERIFIER_MODEL`.

## 2. Libraries and services

| Technology | Role | Needed in |
| --- | --- | --- |
| Python 3.12, uv | Runtime, lockfile dependencies | All |
| FastAPI, uvicorn | HTTP, routing, validation, streaming | MVP |
| Pydantic v2, pydantic-settings | Schemas and config from env | MVP |
| httpx (async) | Upstream calls to Ollama | MVP |
| redis-py (`redis.asyncio`) | Lua scripts, L1 cache, key cache | MVP |
| qdrant-client (`AsyncQdrantClient`) | L2 cache (`query_points`) | MVP |
| SQLAlchemy 2.0 async, asyncpg, Alembic | Postgres access and migrations | MVP |
| presidio-analyzer, presidio-anonymizer 2.2.366, spaCy 3.8 `en_core_web_md` (`SPACY_MODEL`) | PII detection/redaction (no neural components, ADR-012); NER for the mismatch guard (Phase 5) | MVP |
| google-re2 | Tenant banned patterns in linear time (no ReDoS on the single worker) | MVP |
| prometheus-client 0.26.0, structlog | Metrics and JSON logs | MVP (metrics wired in Phase 7, T7.1) |
| Redis 7, Qdrant ≥ 1.11, PostgreSQL 16 | Stores (Docker, pinned tags) | MVP |
| Prometheus, Grafana | Metrics storage, dashboard, alerts | V1 (see DA-1 / OD-1) |
| pytest, pytest-asyncio, respx, fakeredis, testcontainers, pytest-cov (DA-5) | Tests | All |
| k6 (Docker image `grafana/k6:2.4.0`, no local install) | Load tests (`steady.js` from T7.7, `overload.js`) | V1 |
| ruff, mypy, pre-commit, GitHub Actions, gitleaks, pip-audit | Quality and CI | All |
| matplotlib, pandas, datasets | Eval charts, QQP loading | Eval only (`eval` dependency group, `--group eval`). `datasets==5.2.0` (T8.1), which also brings pandas, pyarrow and huggingface_hub; `matplotlib==3.11.2` (T8.3, report chart) |
| Cloudflare Tunnel (cloudflared), Cloudflare Access | Public HTTPS, auth in front of Grafana/UI | Deploy |
| Next.js (App Router, TypeScript), Tailwind, TanStack Query | Admin UI | V1.1 |

The spaCy model is a pinned wheel URL dependency in `proxy/pyproject.toml` (installed by `uv sync`, so baked into the image), never downloaded at startup. `en_core_web_md` (~40 MB) is the default: measured on the dev machine (CPU), load 5.6 s, first call 1.4 s (absorbed by a warm-up), then ~8 ms per short prompt with the full pipeline, ~380 MB process RSS with Presidio; the PII scan now runs no neural components (ADR-012): p95 3.9 ms over the 60-prompt table, ~19 ms for 11k characters. `en_core_web_lg` (~560 MB, ~800 MB+ resident) does not fit beside Ollama on the dev machine. Since ADR-011/ADR-012 the model's neural components serve only the mismatch guard's NER; judge lg against md there (Phase 5).

## 3. Deliberately not used

| Not used | Instead | Why |
| --- | --- | --- |
| Celery / any broker | In-process batch writer + scheduler container | Millisecond jobs do not justify a broker ([ADR-003](decisions/ADR-003-no-celery.md)) |
| LangChain in the core proxy | Direct httpx | Need direct control of streaming and routing |
| Redux Toolkit | TanStack Query | Add only if shared client state becomes complex |
| Nginx | Cloudflare Tunnel | Optional, VPS only |
| pgvector | Qdrant | [ADR-008](decisions/ADR-008-qdrant-over-pgvector.md) |
| Kubernetes, Terraform | Docker Compose | Single machine |

## 4. Version pins (fill in during Phase 0)

| Component | Pinned version | Date pinned |
| --- | --- | --- |
| Python | 3.12.16 locally (`requires-python >=3.12,<3.13`); CI takes the latest 3.12.x from setup-uv | 2026-12-10 |
| uv | 0.13.13 | 2026-12-10 |
| FastAPI | 0.166.0 | 2026-12-10 |
| uvicorn[standard] | 0.56.0 | 2026-12-10 |
| httpx | 0.29.0 | 2026-12-10 |
| pydantic-settings | 2.16.4 | 2026-12-10 |
| structlog | 26.1.0 | 2026-12-10 |
| anyio (direct since T1.7: shielded stream cleanup) | 4.16.0 | 2026-12-10 |
| ruff / mypy | 0.17.6 / 2.4.1 | 2026-12-10 |
| pytest / pytest-asyncio / pytest-cov / respx | 9.2.0 / 1.5.0 / 7.1.0 / 0.23.1 | 2026-12-10 |
| openai (dev, API-contract tests) | 3.66.0 | 2026-12-10 |
| pre-commit | 4.7.0 (`uv tool`); hooks ruff-pre-commit v0.17.6, gitleaks v8.30.1 | 2026-12-10 |
| SQLAlchemy[asyncio] / asyncpg / Alembic | 2.1.10 / 0.32.0 / 1.20.1 | 2026-12-10 |
| redis (redis-py, `redis.asyncio`) | 8.2.0 (RESP3 on the wire by default) | 2026-12-10 |
| fakeredis (dev) | 2.41.0 | 2026-12-10 |
| PyYAML (dev: deploy config tests) | 6.0.4 | 2026-12-12 |
| testcontainers[postgres,qdrant,redis] (dev) | 4.15.0 (use `testcontainers.community.*`) | 2026-12-11 (qdrant extra) |
| qdrant-client | 1.20.0 (REST, `check_compatibility=False`: both sides pinned; within one minor of the v1.20.3 server) | 2026-12-11 |
| presidio-analyzer / presidio-anonymizer | 2.2.366 / 2.2.366 | 2026-12-10 |
| spaCy / en_core_web_md (wheel URL) | 3.8.21 / 3.8.0 | 2026-12-10 |
| google-re2 | 1.1.20261208 | 2026-12-10 |
| Proxy image base | `python:3.12.16-slim`, `ghcr.io/astral-sh/uv:0.13.13` | 2026-12-10 |
| Redis image | `redis:7.4.12` | 2026-12-10 |
| Qdrant image | `qdrant/qdrant:v1.20.3` | 2026-12-10 |
| Postgres image | `postgres:16.16` | 2026-12-10 |
| Prometheus / Grafana images | `prom/prometheus:v3.17.0` / `grafana/grafana:13.4.0` | 2026-12-12 |
| cloudflared image | | |

## 5. Official references to pin from

Ollama API and OpenAI compatibility, FastAPI, HTTPX, Redis scripting, Qdrant multitenancy and filtering, Presidio, SQLAlchemy 2.x, Alembic, Prometheus, Grafana, Docker Compose, k6, Cloudflare Tunnel.
