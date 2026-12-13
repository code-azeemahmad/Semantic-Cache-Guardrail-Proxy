# Security

The gateway adds privacy and safety **controls**. It reduces risk; it does not guarantee safety. State this in the README and any demo.

## 1. Assets and threats

| Asset | Threat | Severity | Primary controls |
| --- | --- | --- | --- |
| Tenant cache contents | Cross-tenant leakage via L1/L2 | Critical | Tenant from key only; tenant in every Redis key and Qdrant filter; single Qdrant repository; isolation test in CI |
| User PII | Persisted in cache, DB or logs | Critical | Never cache PII requests; redaction before model; no prompt logging in prod; log-scan test |
| Correctness | Semantic wrong hit returns a wrong answer | Critical | Mismatch guard, eval-chosen threshold, low default TTL, per-tenant flush, `cache=bypass` |
| API keys | Theft, brute force, logging | High | 32 random bytes, HMAC with pepper, shown once, never logged |
| Admin API | Unauthorized tenant/key changes | High | Separate `ADMIN_TOKEN`, constant-time compare, never public |
| Metrics | Tenant IDs, traffic and capacity read by anyone who reaches the port | Medium | Separate `METRICS_TOKEN` bearer, constant-time compare, never public |
| GPU capacity | Abuse / overload | High | Rate limit, budget, semaphore, bounded queue, body and `max_tokens` caps |
| Model behavior | Prompt injection | Medium | Weighted heuristics (flag/block), output checks; documented as risk signals |
| Ollama, stores | Direct access | High | Not published; Ollama on 127.0.0.1 only (ADR-016); Qdrant API key; non-default Postgres password |

## 2. Authentication and keys

- Client keys: `sk-` + 32 random bytes (`secrets.token_bytes`) as fixed-width base62, 43 chars, so every key is 46 chars (`gateway/auth/keys.py`). Shown once on creation. Stored as HMAC-SHA256 lowercase hex with `API_KEY_PEPPER` (at least 32 chars, checked at startup; generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"`). The display prefix is the first 8 chars (`sk-` + 5 random chars): for identification only, not unique, never used for lookup. Tokens that are not well-formed are rejected before hashing. Never log a raw key; `IssuedKey` hides it from `repr`, and settings validation errors never echo input values.
- **Rotating the pepper invalidates every key.** Document this in the runbook; rotation means re-issuing all keys.
- Revocation: `DELETE /admin/keys/{id}` sets `revoked_at`, then overwrites `apikey:{hash}` with a revoked record so it takes effect immediately (a cached key would otherwise stay valid up to 300 s, or 1 h if Postgres is also down, ADR-017). If Redis cannot be written the call is 503 and must be retried.
- Lookup (`auth/lookup.py`): one fixed 401 message for missing, malformed, unknown and revoked keys; lookup only by `key_hash`; unknown keys are not cached; the proxy refuses to start without `API_KEY_PEPPER` or `DATABASE_URL`, and malformed store URLs fail with fixed text (`REDIS_URL` and `DATABASE_URL` are secrets in settings). Cache write-backs are compare-and-set on the read's start time, and admin writes are stamped after the commit, so revocation records written by the admin API always win a race. While Postgres is down a stale entry (up to 1 h old) is served; the accepted risk is a revocation whose Redis overwrite failed followed by a Postgres outage ([ADR-017](decisions/ADR-017-auth-cache-serve-stale.md)). The log sanitizer redacts any value containing `sk-`. Under sustained overload of the model queue, `POST /v1/chat/completions` answers 503 before the key is checked (ADR-018, narrowed by ADR-020), so a caller without a valid key can tell when the gateway as a whole is saturated (503 instead of 401). This reveals aggregate load only, nothing about a key or tenant; the response time does not depend on the key, because no lookup runs. Accepted (no per-IP limit is planned that would narrow it).
- Admin: `ADMIN_TOKEN` (≥ 32 chars, checked in settings) compared with `hmac.compare_digest`, also when the header is malformed; unset token closes the admin API. Metrics: `METRICS_TOKEN` (≥ 32 chars, must differ from `ADMIN_TOKEN`: settings refuse to start otherwise), same comparison (`api/bearer.py`); unset closes `/metrics`. Prometheus reads it from the Compose secret `metrics_token` (`/run/secrets/metrics_token`, `credentials_file`), so it is never in `prometheus.yml`. Admin routes, `/metrics` and `/readyz` are blocked on the public hostname by a Cloudflare rule.

## 3. Tenant isolation (by construction)

1. `tenant_id` is derived only from the authenticated key; any tenant field in the body is ignored for scoping.
2. Every Redis key that holds tenant data includes the tenant.
3. Only `cache/semantic.py` imports `qdrant_client`; every function there that reads or writes points takes `tenant_id` as a required argument and adds it to the query filter. `SemanticCache` owns its client (`SemanticCache.from_url`); the app keeps that object, never the raw client, so no other module can query without the filter. The only tenant-less operations allowed: creating or checking the collection and its indexes (`ensure_collection`), closing the client, and (Phase 7 scheduler) deleting expired points filtered on `expires_at` alone, taking no caller input but the time (validated; the scheduler passes its clock minus 60 s). Tenant IDs are written and filtered as canonical text rebuilt from the UUID's integer (`keys.tenant_text`), so a UUID subclass's `__str__` cannot choose the scope.
4. Never search globally and filter in application code. Each L2 result is still checked against the query's scope after the search and dropped if it differs (defense in depth, not a substitute for the filter).
5. Tests: tenant B never gets tenant A's answer on L1 or L2 over 100 randomized prompts (AT-3); tenant-ID spoofing in body/headers has no effect. The scope must be in the Qdrant query, not only re-checked: `test_semantic.py` captures the filter sent and has a case where another tenant's closer points would fill a global top 3 (fails when the filter is dropped).

The `.claude/hooks/arch-guard.sh` hook and the `tenant-isolation-reviewer` subagent enforce rules 3–4 during development.

## 4. PII handling

- Presidio PII detection on input (default `pii_mode=redact`); the model receives placeholders like `<EMAIL_ADDRESS>`. Structured PII only: emails, phone numbers, cards, IBANs, IP addresses, US SSNs. Personal names, street addresses and places are **not** treated as PII ([ADR-011](decisions/ADR-011-structured-pii-only.md); names and places redacted ordinary questions such as "Who was Albert Einstein?", and Presidio never detected street addresses), so a prompt carrying only those reaches the model, can be cached and can be served to other users of the same tenant. Stop strings and the `response_format` JSON are scanned too; PII there is not redacted but blocks (403 `pii`) in redact/block mode and flags in flag mode. With `pii_mode=off` nothing is scanned: PII in such a tenant's prompts reaches the model, the logs filter still applies, and the request is cacheable in L1 (which stores only a digest of the prompt) but never in L2, whose payload holds the prompt text ([ADR-015](decisions/ADR-015-l2-budget-startup-and-ner.md)).
- PII requests are **never cached** in the MVP ([ADR-005](decisions/ADR-005-never-cache-pii.md)): the answer can echo PII even when the prompt was redacted.
- Output check scans answers for PII (the same structured identifiers; names in answers do not count); a hit makes the response non-cacheable. With `output_mode=buffered` the scan runs before delivery and follows the tenant's `pii_mode` (redact, block, flag, off; see design.md section 7); with the default `streaming` mode the answer is delivered as it is generated and only the cache is protected.
- Cache keys (`cache/keys.py`, ADR-014) are unsalted SHA-256 hashes of the normalized prompt: a short prompt's hash can be guessed and confirmed, so digests, `system_hash`, `params_hash`, `exact:` keys and point IDs never go into logs, headers or metric labels (`SAFE_VALUE` would accept 64-hex values, so never add such a field to `SAFE_FIELDS`). The extra exposure in the stores is small: the entry beside the key already holds the answer, and the L2 payload holds the normalized prompt.
- No prompt or answer text in logs unless `LOG_PROMPTS=true`, which production forces off. `guardrail_flags` stores categories only.
- Log filter (`gateway/logs.py`, on whenever `LOG_PROMPTS` is off): only allowlisted keys with scalar values survive (`SAFE_FIELDS`; names of dropped keys go to `dropped_fields`); exceptions become `error_class` (no message, no traceback); events must be snake_case constants (`invalid_event` otherwise); standard-library logs (uvicorn, asyncio, httpx, redis, later qdrant) pass the same filter; loggers that put user text in their messages (`TEXT_BEARING_LOGGERS`: `presidio-analyzer`, `presidio-anonymizer`, `decision_process`) are disabled unless `LOG_PROMPTS`, so no record reaches any handler (caplog, Sentry) and keep their message only for uvicorn's lifecycle loggers. Add a key to `SAFE_FIELDS` only if its values can never carry user text, and give it a specific name (`admission_reason`, not `reason`): a generic name would let any later log call pass a digest or IP through it.
- No client IPs or query strings in logs: uvicorn's access log is off (`--no-access-log`, and the logger is disabled anyway); WebSockets are off (`--ws none`, the gateway has no WebSocket routes, and uvicorn would log the handshake's address and query); uvicorn messages are kept only for fixed lifecycle templates; `request_completed` records method, route template (never the raw path), status, duration and request ID.
- Guardrail block messages name the category, never the matched text.
- English-only detection. Locally relevant formats (e.g. Pakistani phone numbers, CNIC) need custom recognizers **and tests** before support is claimed (open decision OD-5).
- Test (AT-4): Redis, Qdrant, Postgres and captured logs contain no raw PII values. The log half runs now (`tests/unit/test_pii_never_logged.py`, T3.7): every request path with PII (all `pii_mode`s, stream and not, blocks, guard timeouts, provider failures and a bug whose message holds PII, answers echoing PII, invalid bodies, PII in headers) through the whole app at DEBUG, scanning the JSON log stream, every record a handler sees, and raw stdout/stderr for each value as written, lowercased and as bare digits; error responses must not echo the values either. The store half (`tests/integration/test_at4_pii_stores.py`, T9.3) sends the 30 PII values under every `pii_mode`, streamed and not, plus answers carrying PII in streaming and buffered mode, then scans every Redis key and value, every Qdrant payload and every row of every Postgres table with the same matcher; positive controls check that clean entries were stored and found, so an empty scan is not an empty store.

## 5. Secrets

- Secrets only in git-ignored `.env`; `.env.example` lists names only.
- gitleaks in pre-commit and CI; pip-audit in CI; Dependabot on.
- Claude Code is denied `Read`/`Edit` on `.env` files by `.claude/settings.json`; `guard-secrets.sh` blocks shell commands that print them.

## 6. Infrastructure hardening

- Containers non-root; images pinned; multi-stage build.
- No published host ports for Redis, Qdrant, Postgres in production; public traffic only via cloudflared.
- Ollama never exposed: it listens on the WSL2 loopback (127.0.0.1) only and containers reach it with host networking, so no firewall rule is involved ([ADR-016](decisions/ADR-016-ollama-and-docker-in-wsl2.md)).
- Grafana: anonymous access off, strong `GRAFANA_ADMIN_PASSWORD`, behind Cloudflare Access.
- CI on a public repo uses GitHub-hosted runners only (no self-hosted runner on the home PC).

## 7. Security checklist (must be complete for v1.0.0)

- [ ] API keys from secrets, shown once, stored as HMAC-SHA256 with a pepper; constant-time admin token compare
- [ ] Tenant ID only from the authenticated key; every Redis key and Qdrant query includes it; isolation test in CI
- [ ] Raw PII never stored: PII requests not cached, prompts not logged in production, log-scan test
- [ ] Guardrail block messages name the category and never echo matched text
- [ ] Request body size limit (256 KB → 413, `api/body_limit.py`) and `max_tokens` cap; rate limits and budgets on by default for new tenants
- [ ] `/admin`, `/metrics`, `/readyz` not reachable through the public hostname
- [ ] Redis, Qdrant and Postgres not published on host ports in production; Qdrant API key set; non-default Postgres password
- [ ] Grafana anonymous access off, strong password, behind Cloudflare Access
- [ ] Containers non-root, images pinned, Dependabot on, gitleaks and pip-audit in CI, `.env` git-ignored
- [ ] Ollama never exposed directly: listens on 127.0.0.1 only (ADR-016)
- [ ] Documented limits: injection heuristics and PII detection reduce risk but do not eliminate it; personal names, street addresses and places are not detected as PII, so they can be cached and served within a tenant ([ADR-011](decisions/ADR-011-structured-pii-only.md)); cached answers can be stale until TTL or flush

## 8. Security tests

pip-audit, gitleaks, ruff `S` rules, PII leak test, auth bypass, tenant-ID spoofing, malformed JSON, oversized bodies, invalid/revoked keys → 401. Details in [testing.md](testing.md).
