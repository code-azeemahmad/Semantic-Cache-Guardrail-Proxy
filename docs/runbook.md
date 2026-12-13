# Runbook

Operating procedures for the local and production-demo stack. Commands assume a WSL2 shell in the repo root. Compose shorthand: `DC="docker compose --env-file .env -f deploy/compose.yaml -f deploy/compose.prod.yaml"`.

## 1. Start and stop

| Action | Command |
| --- | --- |
| Start dev stores | `make up` |
| Start prod stack | `$DC pull && $DC up -d` (migrate runs first via `depends_on`) |
| Add observability (dev) | `make obs-up`, then Grafana at `http://localhost:3000` (user `admin`, `GRAFANA_ADMIN_PASSWORD`), dashboard Gateway → Gateway overview; Prometheus at `http://localhost:9090` (target `gateway` is up only while `make dev` runs and both sides have the same `METRICS_TOKEN`; a 401 there means they differ or it is unset) |
| Stop | `make down` / `$DC down` (never `down -v` unless you intend to delete volumes) |
| Health | `curl -s localhost:8000/readyz` (LAN only) |

Before starting: Ollama running (dev: systemd inside WSL2, CPU only; see [dev-environment.md](dev-environment.md)), and `ollama ps` lists the primary, fallback and embedding models. If a model is missing from `ollama ps` (after an Ollama or VM restart, or an OOM kill), load it directly, not through the gateway, whose timeouts cancel a cold load (FM-16):

```bash
curl -s localhost:11434/api/embed -d '{"model":"nomic-embed-text","input":"search_query: warm"}' >/dev/null
curl -s localhost:11434/api/generate -d '{"model":"gemma2:2b","prompt":"ok","stream":false,"options":{"num_predict":1}}' >/dev/null
```

(Use the names in `PRIMARY_MODEL`, `FALLBACK_MODEL` and `EMBED_MODEL`.) On the 3.6 GB VM (before T7.7; now ~5.8 GiB) the fallback could not load beside the other two without an OOM kill; see dev-environment.md section 6 for the memory and swappiness the stack needs.

Steady load (dev, T7.7): with `make dev` running and the models loaded, `API_KEY=<tenant key> make load-steady` (5 VUs, 5 min; add `ADMIN_TOKEN` and `TENANT_ID` to flush that tenant's cache first). Use a dedicated tenant: its default policy (60 requests/minute, 200k tokens/day) covers one run. Pass the key through the environment, never as an argument. Details and how to compare with Grafana and `/admin/stats`: [testing.md](testing.md) section 2.

## 2. Tenants and keys

| Task | How |
| --- | --- |
| Create tenant | `POST /admin/tenants` (creates default policy), or `uv run --project proxy python scripts/seed.py [--name demo]` (idempotent: reports an existing tenant) |
| Create key | `POST /admin/tenants/{id}/keys`, or `uv run --project proxy python scripts/create_key.py --tenant demo [--name cli]`: the key alone on stdout (`KEY=$(...)` works), details on stderr; the full key is shown **once**. Scripts read `DATABASE_URL`/`API_KEY_PEPPER` from the environment or `./.env` (run from the repo root); exit 0 ok, 1 failure, 2 bad arguments |
| Revoke key | `DELETE /admin/keys/{key_id}` (overwrites `apikey:{hash}` with a revoked record; immediate) |
| Suspend tenant | `PATCH /admin/tenants/{id}` `{"status": "suspended"}` |
| Change policy | `PUT /admin/tenants/{id}/policy` (validated ranges) |
| Flush tenant cache | `POST /admin/tenants/{id}/cache/flush` (increments `cache_ns`; old entries expire by TTL) |

## 3. Alerts and responses

| Alert | First checks | Action |
| --- | --- | --- |
| Breaker not closed for 2 min (open, or half-open waiting for a successful call) | `ollama ps`, Ollama logs, Breaker state panel; half-open with no traffic stays firing until a request succeeds | Check `journalctl -u ollama` for OOM; `sudo systemctl restart ollama`; verify the model name |
| 5xx rate > 5% for 5 min | `/readyz`, `requests_total{status}` by code, structlog by `request_id` | 503 = capacity/both breakers; 502/504 = Ollama behavior |
| Model queue refusing requests for 2 min | Queue refusals/s by reason panel, queue depth and capacity, `queue_wait_seconds`, tenant traffic (`admission_overload_started` in the logs marks each sustained overload) | Lower tenant `rpm`/`burst`; check CPU load; `OLLAMA_NUM_PARALLEL` is 1 by design (RAM) |
| Gateway not scraped for 1 min (`up{job="gateway"}` is 0) | Prometheus → Status → Targets: the `gateway` error (connection refused = proxy down; 401 = `METRICS_TOKEN` differs or unset); `curl -s localhost:8000/healthz` | Start or restart the proxy; make `.env` and the running proxy agree on `METRICS_TOKEN`, then `make obs-up`. While it fires every other alert is blind. Expected in dev while `make dev` is stopped |
| Rate limits in memory (Redis down) | `$DC ps redis`, Redis logs, memory; `ratelimit_degraded` in proxy logs and the Rate limits panel (it changes only when a request arrives) | Restart Redis; proxy recovers without restart (`ratelimit_recovered` within 5 s of Redis answering). Meanwhile tenants get half their burst and rate, and daily budgets are not enforced |

Alerts go to Discord through `ALERT_DISCORD_WEBHOOK_URL` in `.env` (restart Grafana after changing it: `make obs-up` recreates it). Unset, they only show in Grafana → Alerting, and the `discord` contact point shows a delivery error. Grafana keeps its notification log across restarts: an alert already sent (or already attempted) goes to a new webhook only at its next repeat (4 h) or when it fires again. The other alerts are quiet when there is no traffic or the proxy is not scraped; the not-scraped alert covers the second case. Prometheus → Status → Targets shows whether `gateway` is up.

## 4. Common incidents

- **Wrong cached answer reported:** flush the tenant's cache; collect the pair (without PII) as a near-miss case via `/mismatch-case`; rerun the sweep; consider raising the threshold.
- **Ollama unreachable from containers:** Ollama listens on the WSL2 loopback only, so a container reaches it only with host networking (`host.docker.internal` and the WSL IP fail; [dev-environment.md](dev-environment.md#3-reaching-ollama), ADR-016); check `systemctl status ollama` and `curl 127.0.0.1:11434/api/version` in the distro.
- **Ollama OOM-killed:** `journalctl -u ollama | grep -i oom`; lower `OLLAMA_MAX_LOADED_MODELS` or drop a model; `sudo systemctl restart ollama`.
- **Postgres down:** keys and tenants used in the last hour keep working from Redis: entries older than 5 minutes are served stale (`key_served_stale` / `tenant_served_stale` in the logs, with `age_s`; ADR-017), up to 1 h after their last Postgres read. Keys not seen in that hour, and new keys, get 503 `overloaded` with `Retry-After` (log event `auth_unavailable`) until Postgres is back. A revocation or suspension whose admin call ended in 503 must be retried once Postgres is back, or it may not apply until the stale entry expires; log rows buffer up to 10,000 then drop oldest. Restore Postgres promptly. Request-log events: `request_log_write_failed` (once per outage, error class), `request_log_recovered` (writes resumed), `request_log_dropped` (`count` rows lost: buffer full, or left at shutdown), `request_log_rows_rejected` (`count` rows Postgres refused for their data: check that migrations are applied), `request_log_writer_died` (restart the proxy).
- **Scheduler:** `scheduler_started` / `scheduler_stopped` at start and stop; `scheduler_job_done` (`job`, `count` removed, `more`) after each run; `more: true` means the prune hit its 240 s budget and runs again in 60 s. `scheduler_job_failed` (`job`, `error_class`) means the job is retried after 60 s, doubling on each failure in a row up to its interval (Qdrant: 15 min, Postgres prune: daily). Expired Qdrant points are never served even if cleanup stops (searches filter `expires_at`); a stopped prune only lets the log grow.
- **Downgrading migration 0003:** stop the proxy first. The downgrade deletes the rows the old schema cannot hold (null `cache_status`, outcomes `invalid_request` / `error`), and a proxy still writing such rows would make it fail.
- **Embedding model changed:** create `semantic_cache_v2`, switch config, rerun the sweep, delete the old collection after verification.

## 5. Secrets rotation

| Secret | Procedure | Impact |
| --- | --- | --- |
| `ADMIN_TOKEN` | Update `.env`, restart proxy (and dashboard) | Admin clients need the new token |
| `METRICS_TOKEN` | Update `.env`, restart proxy, `make obs-up` (recreates Prometheus with the new secret) | Scrapes get 401 in between (the gateway-down alert may fire) |
| `API_KEY_PEPPER` | Update `.env`, restart, **re-issue every key** | All existing keys become invalid |
| `ALERT_DISCORD_WEBHOOK_URL` | Delete the webhook in Discord, create a new one, update `.env`, `make obs-up` | No alert delivery in between |
| `TUNNEL_TOKEN` | Rotate in Cloudflare, update `.env`, restart cloudflared | Brief public outage |
| `GRAFANA_ADMIN_PASSWORD` | Update `.env`, then `read -rs NEW` (keeps it out of shell history) and `docker compose --env-file .env -f deploy/compose.yaml -f deploy/compose.observability.yaml exec grafana grafana cli admin reset-admin-password "$NEW"` (the env var is applied only when Grafana first creates its database) | Grafana sessions end |
| DB/Qdrant credentials | Update `.env` and service config, restart | — |

## 6. Backup and restore

- Nightly `scripts/backup.sh` (Windows Task Scheduler via WSL, or cron): `pg_dump -Fc` and a Qdrant snapshot; keep 7 days. Storage location: open decision OD-9.
- The cache is disposable; tenants, keys and policies are what matter.
- Restore (test once before v1.0.0, record the date in `progress.md`):
  1. Stop the proxy and scheduler.
  2. `pg_restore --clean --if-exists -d <db> <dump>` into Postgres.
  3. Optionally restore the Qdrant snapshot, or start with an empty collection.
  4. Flush Redis key cache (`apikey:*`) so lookups re-read Postgres.
  5. Start, check `/readyz`, make one request with a known key.

## 7. Releases

1. All tests and CI green; acceptance tests recorded for v1.0.0.
2. Update `project-management/changelog.md`; tag (`v0.1.0`, `v1.0.0`, `v1.1.0`); CI pushes the image to GHCR.
3. `$DC pull && $DC up -d`; check `/readyz`, one SDK request, Grafana panels.

## 8. Routine maintenance

Monthly: dependency updates (`uv lock --upgrade`), pip-audit, rerun eval. After any model/embedding change: new collection and sweep.
