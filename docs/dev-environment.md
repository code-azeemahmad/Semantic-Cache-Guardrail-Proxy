# Development environment

Windows 11, Docker Desktop, RTX 5060 (8 GB). Ollama runs natively on Windows ([ADR-002](decisions/ADR-002-ollama-on-host.md)); everything else runs in Docker Compose.

## 1. Workflow

- Develop in a **WSL2 Ubuntu** terminal; keep the repo in the Linux filesystem (any path under `~`, e.g. `~/semantic-gateway` or `~/projects/Semantic-Cache-Guardrail-Proxy`), not under `/mnt/c`. File I/O and bind mounts are much faster, and shell scripts and the Makefile work as written.
- Run Claude Code from the repo root inside WSL2 so `.claude/hooks/*.sh` run under bash (DA-6). Hooks need `python3` (preinstalled on Ubuntu) and `uv`.
- `git config core.autocrlf input`; `.gitattributes` forces LF so containers and hooks never see CRLF.
- Ollama native on Windows (direct GPU). Redis, Qdrant, Postgres, proxy and observability in Docker Desktop.

## 2. Ollama server variables (Windows)

Set as user environment variables (Settings → System → About → Advanced system settings → Environment Variables, or `setx` in PowerShell), then quit Ollama from the tray and restart it:

```powershell
setx OLLAMA_CONTEXT_LENGTH 8192
setx OLLAMA_NUM_PARALLEL 2
setx OLLAMA_MAX_LOADED_MODELS 3
setx OLLAMA_KEEP_ALIVE 30m
setx OLLAMA_MAX_QUEUE 64
```

Ollama's default context is 4096; the proxy rejects prompts above ~6,000 tokens.

## 3. Reaching Ollama from Docker

Inside a container, `localhost:11434` is the container. Use `OLLAMA_BASE_URL=http://host.docker.internal:11434` (Docker Desktop provides the name). Verify before building on it:

```bash
docker run --rm curlimages/curl http://host.docker.internal:11434/api/tags
```

If it fails because Ollama listens only on `127.0.0.1`, set `OLLAMA_HOST=0.0.0.0:11434` and restrict port 11434 in Windows Defender Firewall to local and Docker traffic. **Never expose Ollama to the internet.** On Linux hosts add `extra_hosts: ["host.docker.internal:host-gateway"]` to the Compose service.

When running the proxy with `uv run uvicorn --reload` from WSL2 (local dev), use the URL that reaches the Windows host from WSL2 (`localhost:11434` with WSL mirrored networking, otherwise the host IP); record what works in `.env`.

## 4. Verify the Ollama install

```bash
ollama list
curl http://localhost:11434/api/embed -H "Content-Type: application/json" \
  -d '{"model":"nomic-embed-text:latest","input":"search_query: What is semantic caching?"}'
curl http://localhost:11434/v1/chat/completions -H "Content-Type: application/json" \
  -d '{"model":"qwen2.5:3b","messages":[{"role":"user","content":"Explain semantic caching."}],"stream":false}'
```

Use native `/api/embed` for embeddings and OpenAI-compatible `/v1/chat/completions` for chat. `scripts/pull_models.sh` pulls `qwen2.5:3b`, `llama3.2:3b`, `nomic-embed-text`, `qwen2.5:0.5b`.

## 5. VRAM check

After loading all models run `ollama ps`; every model must show 100% GPU. If one spills to CPU, drop `OLLAMA_NUM_PARALLEL` to 1 or `OLLAMA_MAX_LOADED_MODELS` to 2. Record the result in `project-management/progress.md`.

## 6. Docker Desktop resources

Docker Desktop's WSL2 VM is capped by `%UserProfile%\.wslconfig`. Leave enough RAM for Ollama and Windows. Starting container limits: Redis 600 MB, Qdrant 1 GB, Postgres 512 MB, proxy 1.5 GB.

## 7. Environment variables

All names in `.env.example` (values only in `.env`): `ENV`, `OLLAMA_BASE_URL`, `PRIMARY_MODEL`, `FALLBACK_MODEL`, `EMBED_MODEL`, `VERIFIER_MODEL`, `REDIS_URL`, `QDRANT_URL`, `DATABASE_URL`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` (read by Compose; the Postgres image will not start without them), `ADMIN_TOKEN`, `API_KEY_PEPPER`, `MAX_INFLIGHT`, `MAX_QUEUE`, `QUEUE_TIMEOUT_S`, `TTFT_TIMEOUT_S`, `TOTAL_TIMEOUT_S`, `L2_TIMEOUT_MS`, `GUARD_TIMEOUT_MS`, `LOG_LEVEL`, `LOG_PROMPTS`, `GRAFANA_ADMIN_PASSWORD`, `TUNNEL_TOKEN`. Qdrant API key is needed for production hardening ([security.md](security.md)); add its name when Phase 10 starts.

## 8. Make targets

| Target | Does |
| --- | --- |
| `make up` / `make down` | Start/stop Redis, Qdrant, Postgres, then `migrate` (from Phase 2) |
| `make dev` | `uv run uvicorn gateway.main:app --reload` on :8000 |
| `make migrate` | `alembic upgrade head` |
| `make lint` / `make typecheck` | ruff format check + ruff check / mypy --strict |
| `make test` / `make test-int` / `make test-e2e` | Unit / integration / e2e (real Ollama) |
| `make obs-up` | Add Prometheus + Grafana (Phase 7) |
| `make eval` / `make bench` | Threshold sweep / latency bench (Phase 8) |
| `make load-steady` / `make load-overload` | k6 scripts (Phase 9) |
| `make backup` | `scripts/backup.sh` (Phase 10) |
