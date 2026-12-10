# CLAUDE.md: Semantic Cache & Guardrail Proxy

An OpenAI-compatible gateway (FastAPI, 1 uvicorn worker) in front of local Ollama that adds tenant auth, rate limits and budgets, PII and injection guardrails, a two-layer cache (L1 exact in Redis, L2 semantic in Qdrant), a circuit breaker with model fallback, and metrics. Clients change only `base_url` and API key. The value of the project is **measured** engineering: hit rate vs wrong-hit rate, failure tests, latency numbers.

Current phase and next task: `project-management/progress.md`. Task list: `project-management/tasks.md`.

## Read before you work

| Task touches | Read first |
| --- | --- |
| Anything (first time) | `docs/PRD.md`, `docs/architecture.md` |
| Request pipeline, cache, breaker, streaming | `docs/design.md` |
| Endpoints, headers, error codes | `docs/api.md` |
| Postgres tables, Redis keys, Qdrant collection, migrations | `docs/database.md` |
| Auth, keys, tenant isolation, PII | `docs/security.md` |
| Tests, acceptance tests, CI | `docs/testing.md` |
| Threshold sweep, eval dataset | `docs/evaluation.md` |
| Where a file goes | `docs/folder-structure.md` |
| Style, typing, errors, logging, git | `docs/coding-standards.md` |
| Which phase / what "done" means | `docs/implementation-plan.md`, `docs/roadmap.md` |
| Libraries and versions | `docs/tech-stack.md` |
| Failure behavior, drills | `docs/failure-modes.md` |
| Running, deploying, backups | `docs/runbook.md`, `docs/deployment.md`, `docs/dev-environment.md` |
| Why something is the way it is | `docs/decisions/` (ADRs) |

## Non-negotiable rules

- `pipeline/orchestrator.py` is the only module that knows step order. Pure logic (`keys.py`, `mismatch.py`, `breaker.py`, `eligibility.py`) has no I/O and takes time as a parameter.
- Only `cache/semantic.py` imports `qdrant_client`, and every function there requires `tenant_id`. Tenant ID comes from the authenticated key, never the request body. Every Redis key includes it.
- Never cache: PII requests, multi-turn, tool calls, partial/interrupted streams, empty answers, refusals, `finish_reason != "stop"`. When unsure, skip the cache.
- Never log or store raw prompts, answers, API keys or PII (except `LOG_PROMPTS=true` in dev). Never put request IDs, keys or prompts in metric labels.
- Model names live only in config (`PRIMARY_MODEL`, `FALLBACK_MODEL`, `EMBED_MODEL`, `VERIFIER_MODEL`). Embeddings always use the `search_query: ` prefix.
- Never splice two models' text mid-stream; fallback retry only before the first chunk.
- Never edit an applied Alembic migration; write a new one with a working downgrade.
- Errors use OpenAI's error shape via the single `GatewayError` handler. 429 for policy rejections, 503 for capacity, both with `Retry-After`.
- Secrets only in git-ignored `.env`. Never read, print or commit `.env`.

## Workflow

1. Work on **one task** from `tasks.md` at a time, in phase order. Do not start Redis caching, Qdrant, Grafana or the dashboard before the Phase 1 passthrough is solid.
2. Write unit tests before wiring a module in. Run `make lint`, `make typecheck`, `make test` (or the `uv run` equivalents in `docs/testing.md`) before calling a task done.
3. Update `tasks.md` (tick it), `progress.md` (what changed, numbers measured) and `changelog.md` (user-visible changes).
4. Keep docs in sync in the same change: pipeline change → `design.md`; endpoint → `api.md`; schema → `database.md`; new failure path → `failure-modes.md`.
5. Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`), short branches, squash merge.

**Ask before** any major architecture change: adding a process/worker or service, a broker, a new store, changing the cache key, the embedding model or collection, the breaker semantics, or anything that conflicts with an ADR. Propose a new ADR instead of silently diverging.

## Project tooling

- Skills: `/next-task`, `/mismatch-case`, `/eval-sweep`, `/failure-drill`, `/new-adr` (in `.claude/skills/`).
- Subagents: `tenant-isolation-reviewer`, `pii-privacy-auditor`, `reliability-reviewer`, `docs-sync-checker` (in `.claude/agents/`). Run the first two on any change to `auth/`, `cache/`, `guardrails/`, `db/` or logging.
- Hooks (`.claude/settings.json`): ruff on edited Python, architecture guard, migration guard, secret-file guard, unit tests on stop.
