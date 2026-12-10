# Progress

Updated at the end of every task. Newest entry first. Record measured numbers here; they feed the README results, ADR-007 and failure-modes.md.

## Status

| Field | Value |
| --- | --- |
| Current phase | Phase 0: Foundation (in progress) |
| Next task | T0.3 (verify) |
| Last release | none |
| Blockers | `make` and the Docker daemon not visible from the Claude Code shell (needed for T0.3 verification and T0.5) |
| Open decisions | OD-1 … OD-10 ([docs/decisions/README.md](../docs/decisions/README.md#open-decisions)) |

## Phase tracker

| Phase | Status | Started | Finished | Notes |
| --- | --- | --- | --- | --- |
| 0 Foundation | In progress | 2026-12-10 | | |
| 1 Passthrough | Not started | | | |
| 2 Tenants and limits | Not started | | | |
| 3 Guardrails | Not started | | | |
| 4 L1 cache | Not started | | | |
| 5 L2 cache | Not started | | | |
| 6 Reliability (v0.1.0) | Not started | | | |
| 7 Observability | Not started | | | |
| 8 Evaluation | Not started | | | |
| 9 Failure and load | Not started | | | |
| 10 Deploy (v1.0.0) | Not started | | | |
| 11 Admin UI (v1.1.0) | Not started | | | |

## Measurements

| Date | What | Value | Target | Commit |
| --- | --- | --- | --- | --- |
| | `ollama ps` all models 100% GPU? | | yes | |
| | Guardrail p95 | | < 80 ms | |
| | HIT-L1 p95 | | < 15 ms | |
| | HIT-L2 p95 | | < 150 ms | |
| | Miss overhead p95 | | < 60 ms | |
| | Backup restore tested | | before v1.0.0 | |

## Log

### 2026-12-10 (T0.3, in progress)
- `deploy/compose.yaml` written: `redis:7.4.12`, `qdrant/qdrant:v1.20.3`, `postgres:16.16` (tags looked up on Docker Hub), ports on 127.0.0.1, named volumes, memory limits 600m/1g/512m, healthchecks. Postgres user/password/db come from `.env` via `${VAR:?}` (approved; names added to dev-environment §7; `.env.example` gets them in T0.5).
- `docker compose config -q` passes with dummy vars and fails with a clear message without them.
- **Not yet verified:** `up -d --wait` and healthchecks. The Docker daemon is not reachable from this shell (`/var/run/docker.sock` missing; Docker Desktop WSL integration for this distro is probably off). Blocker added below.

### 2026-12-10 (T0.2)
- `proxy/` created with `uv init --package`; `src/gateway/` layout, tool config (ruff `E,F,I,B,UP,ASYNC,S`, mypy strict, pytest asyncio auto + `e2e` marker) in `pyproject.toml`. Pins in docs/tech-stack.md §4, versions looked up on PyPI.
- Only the Phase 0 deps are added; redis, qdrant, sqlalchemy, presidio etc. wait for their phase. Removed the generated author email and `gateway:main` script stub. No `license` field (OD-10 held).
- `uv sync --locked` OK; Python 3.12.16, FastAPI 0.166.0 import verified.

### 2026-12-10 (T0.1)
- Repo kept at `~/projects/Semantic-Cache-Guardrail-Proxy` (Linux filesystem in WSL2, user `ubuntu`); dev-environment.md and folder-structure.md now allow any Linux-filesystem path.
- `git config core.autocrlf input`; `.gitattributes` forces LF.
- Toolchain: uv 0.13.13 (official pinned installer), Python 3.12.16 (`uv python install 3.12`), pre-commit 4.7.0 (`uv tool install`). `make` still missing.
- OD-10 (license) held: no LICENSE file until decided. OD-4 assumed public (DA-4).

### 2026-12-10
- Documentation set created from the merged implementation plan (Level 3). No code yet.
