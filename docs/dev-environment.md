# Development environment

Windows 11 laptop (i7-1355U, 7.5 GB RAM, Intel UHD: no NVIDIA GPU), WSL2 Ubuntu with Docker Engine inside the distro (not Docker Desktop). Ollama runs as a systemd service inside WSL2 on CPU ([ADR-016](decisions/ADR-016-ollama-and-docker-in-wsl2.md), superseding [ADR-002](decisions/ADR-002-ollama-on-host.md)); Redis, Qdrant, Postgres, Prometheus and Grafana run in Docker Compose.

## 1. Workflow

- Develop in a **WSL2 Ubuntu** terminal; keep the repo in the Linux filesystem (any path under `~`, e.g. `~/semantic-gateway` or `~/projects/Semantic-Cache-Guardrail-Proxy`), not under `/mnt/c`. File I/O and bind mounts are much faster, and shell scripts and the Makefile work as written.
- Run Claude Code from the repo root inside WSL2 so `.claude/hooks/*.sh` run under bash (DA-6). Hooks need `python3` (preinstalled on Ubuntu) and `uv`.
- `git config core.autocrlf input`; `.gitattributes` forces LF so containers and hooks never see CRLF.
- Ollama runs as a systemd service inside the same WSL2 distro, on CPU (the machine has no usable GPU; [ADR-016](decisions/ADR-016-ollama-and-docker-in-wsl2.md)). Redis, Qdrant, Postgres and observability in Docker (on this machine Docker Engine inside the WSL2 distro, not Docker Desktop; see section 3 on networking); in dev the proxy runs with `uv run` on WSL2.

## 2. Ollama server variables (WSL2 systemd)

Set in the service drop-in, then reload and restart (needs sudo):

```bash
sudo tee /etc/systemd/system/ollama.service.d/override.conf >/dev/null <<'CONF'
[Service]
Environment="OLLAMA_MODELS=/home/ubuntu/.ollama/models"
Environment="OLLAMA_CONTEXT_LENGTH=4096"
Environment="OLLAMA_NUM_PARALLEL=1"
Environment="OLLAMA_MAX_LOADED_MODELS=3"
Environment="OLLAMA_KEEP_ALIVE=-1"
Environment="OLLAMA_MAX_QUEUE=64"
CONF
sudo systemctl daemon-reload && sudo systemctl restart ollama
systemctl show ollama -p Environment   # verify
```

Why these values: the WSL2 VM (3.6 GB RAM until T7.7, now ~5.8 GiB; section 6) is shared with the Docker stores, so one request at a time and a 4096 context; `KEEP_ALIVE=-1` keeps models resident because a cold load on CPU takes 20–215 s. The proxy rejects prompts above ~3,000 tokens.

## 3. Reaching Ollama

Dev (Phase 1 onward): the proxy runs with `uv run` on WSL2 and uses `OLLAMA_BASE_URL=http://localhost:11434`.

From a container, `localhost` is the container and Ollama listens on `127.0.0.1` only: `host.docker.internal` and the WSL IP both fail; `--network host` works. Container networking for the proxy is decided in Phase 10. Prometheus and Grafana (`make obs-up`) use host networking for the same reason: the Docker engine on this machine runs inside the WSL2 distro (`docker info` reports Ubuntu, not Docker Desktop), so `network_mode: host` is the distro's loopback and Prometheus reaches `make dev` at `127.0.0.1:8000` without the proxy listening on any other address. Under Docker Desktop, host networking would be its own VM's network and the scrape would fail. **Never expose Ollama to the internet.**

## 4. Verify the Ollama install

```bash
ollama list
curl http://localhost:11434/api/embed -H "Content-Type: application/json" \
  -d '{"model":"nomic-embed-text:latest","input":"search_query: What is semantic caching?"}'
curl http://localhost:11434/v1/chat/completions -H "Content-Type: application/json" \
  -d '{"model":"gemma2:2b","messages":[{"role":"user","content":"Explain semantic caching."}],"stream":false}'
```

Use native `/api/embed` for embeddings and OpenAI-compatible `/v1/chat/completions` for chat. Required models: `gemma2:2b` (primary), `qwen2.5:0.5b` (fallback and optional verifier), `nomic-embed-text`.

## 5. Memory check

After loading the primary, fallback and embedding models, run `ollama ps` (expect `100% CPU`) and `journalctl -u ollama --since -10min | grep -i oom` (expect nothing). If Ollama is OOM-killed, unload models or lower `OLLAMA_MAX_LOADED_MODELS`. Record the result in `project-management/progress.md`.

## 6. WSL2 memory and swap

The WSL2 VM is capped by `%UserProfile%\.wslconfig`. The Windows default (half the host, 3.6 GB) is too small for the whole stack: in T7.7 the gemma2:2b runner (~2.0 GB at 4096 context), nomic-embed-text (~0.4 GB), the gateway (~0.65 GB, mostly spaCy `en_core_web_md` + Presidio), the three stores (~0.15 GB) and tooling came to ~3.7 GB before the fallback model, and a fallback load got Ollama OOM-killed. Since T7.7 the VM has ~5.8 GiB RAM and 4 GB swap (`memory=` / `swap=` in `.wslconfig`, then `wsl --shutdown`), measured with `free -m`.

Also set `vm.swappiness=10` (`sudo sysctl vm.swappiness=10`, persisted in `/etc/sysctl.d/99-swappiness.conf`). At the default 60, with 1–2 GB still free, the kernel swapped out ~490 MB of the idle gateway between bursts: every PII scan and L2 lookup then paged in from swap, timed out (guardrail fails closed, L2 skipped), and the slow requests opened the primary's breaker. Check with `grep VmSwap /proc/$(pgrep -f 'uvicorn gateway')/status` (expect ~0).

Windows pages out the VM itself: with ~5.8 GiB of the 7.5 GB host given to WSL2, the VM's idle memory (the model weights, after a few minutes without requests) goes to the Windows page file, invisible inside Linux (`VmSwap` 0). The first request after such a gap ran at 0.1–1.6 tokens/s and took 20–70 s, past the gateway's 20 s first-token limit (T7.8). Under steady traffic the model stays fast. Before a measured run, load the models directly in Ollama right before it starts, and repeat until a 48-token answer runs at full speed (~12 tokens/s).

Container limits: Redis 600 MB, Qdrant 1 GB, Postgres 512 MB, proxy 1.5 GB; Prometheus 256 MB and Grafana 512 MB (T7.8), both with `memswap_limit` equal to `mem_limit`, so they cannot swap. At 256 MB Grafana 13 sat at its limit with ~240 MB in swap and used 1–3.6 CPUs reclaiming memory, which slowed the CPU-only model until requests timed out. Measured under 512 MB: ~250 MB of its own memory plus page cache, 3–25% CPU idle. Do not leave the dashboard open on auto-refresh during a load run: on 2026-12-13 a tab on a 10 s refresh drove Grafana to ~10 cores and starved the gateway (T9.3). Close it, or stop Grafana during the run (Prometheus still records) and look at the fixed time range afterwards.

Whole dev stack with observability (T7.8): gemma2:2b ~2.0 GB, nomic ~0.3–0.4 GB, gateway ~0.7 GB, Grafana up to 0.5 GB, Prometheus ~0.1 GB, stores ~0.15 GB, editor and agent tooling ~0.7 GB. Loading the fallback (~0.5 GB) on top pushed 319 MB of gemma2's weights into swap (6.7 tokens/s). On this laptop, run measured load tests with only the primary and embedding models loaded.

## 7. Environment variables

All names in `.env.example` (values only in `.env`): `ENV`, `OLLAMA_BASE_URL`, `PRIMARY_MODEL`, `FALLBACK_MODEL`, `EMBED_MODEL`, `EMBED_DIM`, `VERIFIER_MODEL`, `REDIS_URL`, `QDRANT_URL`, `DATABASE_URL`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` (read by Compose; the Postgres image will not start without them), `ADMIN_TOKEN`, `API_KEY_PEPPER`, `METRICS_TOKEN` (also read by Compose for Prometheus), `MAX_INFLIGHT`, `MAX_QUEUE`, `QUEUE_TIMEOUT_S`, `TTFT_TIMEOUT_S`, `TOTAL_TIMEOUT_S`, `L2_TIMEOUT_MS`, `GUARD_TIMEOUT_MS`, `PII_QUEUE_MAX`, `BREAKER_WINDOW`, `BREAKER_MIN_CALLS`, `BREAKER_FAILURE_RATIO`, `BREAKER_CONSECUTIVE_TIMEOUTS`, `BREAKER_COOLDOWN_S`, `BREAKER_MAX_COOLDOWN_S`, `BREAKER_PROBE_LEASE_S`, `SPACY_MODEL`, `LOG_LEVEL`, `LOG_PROMPTS`, `GRAFANA_ADMIN_PASSWORD`, `ALERT_DISCORD_WEBHOOK_URL` (optional in dev), `TUNNEL_TOKEN`. Qdrant API key is needed for production hardening ([security.md](security.md)); add its name when Phase 10 starts.

## 8. Make targets

| Target | Does |
| --- | --- |
| `make up` / `make down` | Start/stop Redis, Qdrant, Postgres, then run the one-off `migrate` job (builds the proxy image) |
| `make dev` | `uv run uvicorn gateway.main:app --reload --no-access-log --ws none` on :8000. First tenant and key: `scripts/seed.py`, `scripts/create_key.py --tenant demo` ([runbook](runbook.md) section 2). Needs `API_KEY_PEPPER` and `DATABASE_URL` in `.env` (startup fails closed without them) and Redis/Postgres up (`make up`) for requests to authenticate |
| `make migrate` | `alembic upgrade head` from WSL; needs `DATABASE_URL=postgresql+asyncpg://USER:PASSWORD@localhost:5432/DB` in `.env` (inside Compose, `migrate` builds its URL from `POSTGRES_*`; keep the password URL-safe) |
| `make lint` / `make typecheck` | ruff format check + ruff check / mypy --strict |
| `make test` / `make test-int` / `make test-e2e` | Unit / integration / e2e (real Ollama) |
| `make obs-up` | Add Prometheus (127.0.0.1:9090) + Grafana (127.0.0.1:3000); `make down` stops them too |
| `make eval` / `make bench` | Threshold sweep (T8.2: builds the dataset if the QQP sample is missing, then `eval/sweep.py`, then `eval/make_report.py` (report.md and sweep.svg); needs Ollama with `EMBED_MODEL` and `VERIFIER_MODEL`, no stores) / latency bench (T8.4: `API_KEY=<tenant key> make bench` with `make up` and `make dev` running; `eval/latency_bench.py` writes `eval/report/latency.json`, then the report is rebuilt) |
| `make load-steady` | `loadtest/steady.js` in the `grafana/k6:2.4.0` image on the host network against `make dev` (T7.7). Needs `API_KEY` (a tenant key) in the environment; optional `ADMIN_TOKEN` + `TENANT_ID` flush that tenant's cache first. Settings by environment only, the key never on the command line ([testing.md](testing.md) section 2). Summary JSON in git-ignored `loadtest/results/` |
| `make load-overload` | k6 overload, ramp to 50 VUs (`loadtest/overload.js`, AT-6; needs `API_KEY`) |
| `make backup` | `scripts/backup.sh` (Phase 10) |
