# Folder structure

One monorepo. Create directories only when their phase starts (phase in brackets).

```
semantic-gateway/                 # repo root (any Linux-filesystem path in WSL2)
  CLAUDE.md                     # Claude Code index and rules (this doc set)
  README.md
  .claude/                      # Claude Code: settings.json, hooks/, skills/, agents/, mcp/
  .github/workflows/ci.yml      # [0] lint + unit; [10] integration, audits, image push
  .env.example                  # [0] names only
  .pre-commit-config.yaml       # [0] ruff, mypy, gitleaks
  .gitattributes, .gitignore
  Makefile                      # [0] targets in dev-environment.md
  proxy/                        # [0] Python package (uv project)
    pyproject.toml, uv.lock, Dockerfile, alembic.ini
    migrations/                 # [2] Alembic versions (never edit applied ones)
    src/gateway/
      main.py                   # [0] app factory + /healthz; [1] lifespan (shared clients)
      config.py                 # [0] pydantic-settings; the only home of model names
      logs.py                   # [1] structlog JSON with the field allow-list
      provisioning.py           # [2] logic behind scripts/seed.py and scripts/create_key.py
      api/                      # [1] chat.py, relay.py, upstream.py, sse.py, request_id.py, schemas.py, errors.py,
                                # app_state.py; [2] admin.py, admin_schemas.py, auth.py; [6] health.py (/readyz); [7] metrics.py (/metrics),
                                # admin_log.py + admin_log_schemas.py (/admin/requests, /admin/stats);
                                # admin_db.py (DB errors → 503), body_limit.py (413), bearer.py (constant-time token check)
      pipeline/                 # [4] context.py, orchestrator.py, eligibility.py; [5] l2.py; [6] buffered.py
      auth/                     # [2] key hashing, lookup, generation, tenant state; read_through.py, redis_json.py,
                                # key_cache.py, key_directory.py, tenant_store.py; freshness.py (ADR-017, pure)
      ratelimit/                # [2] token_bucket.lua, limiter.py, tokens.py, keys.py, gate.py, degraded.py
      guardrails/               # [3] base, pii, injection, limits, output [6], runner
      cache/                    # [4] keys, exact, replay; [5] semantic, mismatch, verifier, entities
      providers/                # [1] base, ollama, models; [5] embeddings; [6] breaker, router, concurrency
      metrics/                  # [7] prom.py (metric definitions and helpers), __init__.py
      db/                       # [2] models, session, repo; [7] request_row (log row, facts), log_writer, log_queries (admin reads)
      scheduler/                # [7] run.py (jobs and loop), __init__.py
    tests/
      unit/                     # pure logic
      integration/              # testcontainers + mock Ollama
      e2e/                      # real Ollama, @pytest.mark.e2e
      fakes/mock_ollama.py      # [1]
  eval/                         # [8] data/ (manifest.json; qqp_*.jsonl and cache/ git-ignored), build_dataset.py, sweep.py, make_report.py, latency_bench.py, report/ (report.md, sweep.svg, sweep.csv, pairs.csv, summary.json, latency.json)
  dashboard/                    # [11] V1.1 Next.js
  loadtest/                     # [7] steady.js; [9] overload.js; results/ (k6 summaries, git-ignored)
  deploy/                       # [0] compose.yaml; [7] compose.observability.yaml, prometheus/prometheus.yml,
                                #     grafana/provisioning/{datasources,dashboards,alerting}/, grafana/dashboards/gateway.json;
                                # [10] compose.prod.yaml, redis/, cloudflared/
  scripts/                      # [2] seed.py, create_key.py; [0] pull_models.sh; [10] backup.sh
  docs/                         # specs (this doc set), decisions/, failure-modes.md, runbook.md
  project-management/           # tasks.md, progress.md, changelog.md
```

## Placement rules

| Rule | Why |
| --- | --- |
| `pipeline/orchestrator.py` is the only file that knows step order | One place to read the request flow |
| Pure logic (`keys.py`, `mismatch.py`, `breaker.py`, `eligibility.py`) has no I/O and takes time as a parameter | Fast deterministic unit tests |
| `cache/semantic.py` exposes only functions that require `tenant_id`; nothing else imports `qdrant_client` | Isolation by construction (enforced by `arch-guard.sh`) |
| Router behind `ModelProvider` (`chat`, `stream_chat`, `health_check`) | No Ollama specifics leak |
| Model names only in `config.py` / `.env.example` (and `tests/unit/test_config.py`, which checks the defaults) | One switch point (enforced by `arch-guard.sh`) |
| Lua scripts live beside their Python wrapper (`ratelimit/token_bucket.lua`) | Loaded once at startup |
| Tests mirror the package layout under `unit/`: `src/gateway`, and `eval/` as `unit/eval/` (T8.1) | Easy to find |
| If `make` is awkward on Windows, run from WSL2 or use plain scripts | Plan's workflow |

## Test file naming

`tests/unit/<package>/test_<module>.py`, `tests/integration/test_<feature>.py`, `tests/e2e/test_failures.py`.
