# Deployment

Deploy on the PC that already runs the models; expose it through a free Cloudflare Tunnel. Recurring cost is roughly a domain plus electricity.

## 1. Environments

| Environment | How it runs |
| --- | --- |
| Local dev | Ollama as a systemd service in WSL2, CPU ([ADR-016](decisions/ADR-016-ollama-and-docker-in-wsl2.md)); `make up` (WSL2) starts Redis, Qdrant, Postgres; proxy via `uv run uvicorn --reload`; `LOG_PROMPTS=true` allowed |
| CI | GitHub Actions, service containers and testcontainers, mock Ollama |
| Production demo | Same PC; full Compose stack with `compose.prod.yaml` and cloudflared; proxy reaches Ollama at `127.0.0.1:11434` with host networking (ADR-016; container networking finalized in Phase 10); `LOG_PROMPTS` forced off |

## 2. Containers

- One proxy image, three commands: `uvicorn gateway.main:app --workers 1 --no-access-log --ws none`, `python -m gateway.scheduler.run`, `alembic upgrade head`.
- Multi-stage build on `python:3.12-slim`, `uv sync --frozen --no-dev`, spaCy model baked in, non-root user. Expect ~1.2 GB.
- Healthchecks on every service; `depends_on: condition: service_healthy`. Pin image versions.
- Limits (starting point): Redis 600 MB, Qdrant 1 GB, Postgres 512 MB, proxy 1.5 GB.
- Redis config: `maxmemory 512mb`, `maxmemory-policy volatile-lru`.
- **Proxy networking (decide in Phase 10): keep Redis off Docker's port proxy.** An L1 hit makes ~5 sequential Redis round trips (key, tenant state, rate-limit script, L1 read, budget settle). Reached directly (a Compose network), HIT-L1 p95 is ~12–14 ms; through a published port (`127.0.0.1:6379`, what `--network host` or the dev setup's `uv run` uses) each round trip costs ~0.8 ms more and p95 is ~22 ms, over the 15 ms target (T4.6). If the proxy needs host networking to reach Ollama, measure HIT-L1 again or cut round trips on the hit path.

Compose files: `deploy/compose.yaml` (stores + migrate), `deploy/compose.observability.yaml` (Prometheus, Grafana), `deploy/compose.prod.yaml` (restart policies, limits, no published ports, cloudflared).

## 3. Public access

1. Optional domain (~$10–12/yr) on Cloudflare DNS. Without one, quick tunnels give a random `trycloudflare.com` URL that changes on restart (fine for one-off demos).
2. Named tunnel; token in `TUNNEL_TOKEN`; cloudflared connects outbound (no router ports).
3. `api.<domain>` → proxy, only `/v1/*`. `grafana.<domain>` → Grafana. Cloudflare rule blocks `/admin`, `/metrics`, `/readyz`.
4. Cloudflare Access in front of Grafana and the V1.1 dashboard.
5. Never expose Ollama, Redis, Qdrant or Postgres publicly or on published host ports in production.

Moving to a VPS later: Nginx or Caddy as TLS edge with `proxy_buffering off` on the chat route, and secure private connectivity to the Ollama host.

## 4. CI/CD

- PRs: `uv sync`, ruff, mypy, unit + integration tests, pip-audit, gitleaks.
- Tags: build and push to GitHub Container Registry.
- Deploy manually: `docker compose -f compose.yaml -f compose.prod.yaml pull && docker compose -f compose.yaml -f compose.prod.yaml up -d`.
- No self-hosted runners on the home PC for a public repo.

## 5. Monitoring and alerts

Grafana alerts (Discord webhook, OD-8 decided; `ALERT_DISCORD_WEBHOOK_URL` in `.env`; provisioned from `deploy/grafana/provisioning/alerting/`, rules and reasoning in [design.md §9](design.md#9-observability)): breaker not closed > 2 min; 5xx rate > 5% for 5 min; requests refused for a full model queue for 2 min; Redis degraded mode on; gateway not scraped for 1 min (`up{job="gateway"} == 0`, also a token mismatch). Production needs the webhook set: unset, the alerts only show in Grafana.

## 6. Maintenance

- After any model or embedding change: new Qdrant collection, rerun the sweep.
- Monthly dependency updates, then rerun the eval.
- Nightly backup ([runbook.md](runbook.md#backup-and-restore)).

## 7. Estimated costs

| Item | Cost |
| --- | --- |
| Ollama, models, Docker, Redis, Qdrant, Postgres, Prometheus, Grafana | $0 |
| Cloudflare Tunnel and Access | $0 (free plan) |
| GitHub repo, Actions, Container Registry | $0 for public repos |
| Domain | ~$10–12/year, optional |
| Electricity for an always-on GPU PC | ~$5–25/month; run the demo only when needed |
| Cloud GPU (not recommended) | ~$150+/month 24/7; rent hourly for a live demo instead |

Domain, electricity and GPU figures are approximate from the plan and were not looked up; check current rates.
