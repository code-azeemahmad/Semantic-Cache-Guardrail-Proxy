# Data design

PostgreSQL holds four tables, Redis holds counters, the exact cache and the key cache, and Qdrant holds one collection for the semantic cache. Raw prompts are never stored (an optional redacted-prompt column may exist in dev only).

## 1. PostgreSQL 16

### tenants

| Column | Type | Notes |
| --- | --- | --- |
| id | uuid PK | |
| name | text unique | |
| status | text default `active` | CHECK `active` or `suspended` |
| cache_ns | integer default 1 | CHECK ≥ 1. Flush only ever increments it (`SET cache_ns = cache_ns + 1`), never sets a value |
| created_at | timestamptz | |

### api_keys

| Column | Type | Notes |
| --- | --- | --- |
| id | uuid PK | |
| tenant_id | uuid FK → tenants, ON DELETE CASCADE, indexed | |
| key_hash | char(64) unique | HMAC-SHA256 hex; CHECK lowercase `^[0-9a-f]{64}$` (a raw key can never fit) |
| prefix | varchar(12) | 8-char display prefix, CHECK `^sk-[0-9A-Za-z]{5}$` (migration 0002); not unique, never a lookup key |
| name | text | |
| created_at | timestamptz | |
| last_used_at | timestamptz | Updated at most once per minute |
| revoked_at | timestamptz null | |

### policies

One row per tenant (PK/FK `tenant_id`, ON DELETE CASCADE). All defaults are server defaults, so a bare `INSERT INTO policies (tenant_id)` gets them. Modes that weaken protection (`off`) must be explicit, never defaults. Positive CHECKs on `rpm`, `burst`, `daily_token_budget`, `max_prompt_tokens` and both TTLs; `verify_band` and `max_cache_temperature` ≥ 0.

| Column | Default | Constraint / notes |
| --- | --- | --- |
| rpm | 60 | Bucket refill rate |
| burst | 10 | Bucket capacity |
| daily_token_budget | 200000 | |
| max_prompt_tokens | 3000 | Fits `OLLAMA_CONTEXT_LENGTH=4096` with room for the answer |
| pii_mode | `redact` | CHECK off, flag, redact, block |
| injection_mode | `flag` | CHECK off, flag, block |
| banned_patterns | `{}` text[] | |
| cache_enabled | true | |
| semantic_enabled | true | |
| similarity_threshold | 0.90 | CHECK 0.5–1.0; confirmed by the Phase 8 sweep ([ADR-007](decisions/ADR-007-similarity-threshold.md): near-miss wrong hits 1.1%) |
| verify_band | 0.0 | Verifier off |
| max_cache_temperature | 0.3 | |
| exact_ttl_seconds | 3600 | **DA-2** (plan had a single `cache_ttl_seconds` 86400) |
| semantic_ttl_seconds | 86400 | **DA-2** |
| output_mode | `streaming` | **DA-3**: CHECK streaming, buffered |
| updated_at | timestamptz | |

### requests (append-only log)

| Column | Notes |
| --- | --- |
| id | bigint identity PK |
| request_id | uuid unique |
| client_request_id | uuid null, not unique. The client's `X-Request-Id` if it was a valid UUID (correlation only; retries repeat it) |
| tenant_id, api_key_id | uuid |
| created_at | timestamptz; set by the gateway at request start (rows are written in batches, later) |
| model_requested, model_used | `model_used` null on cache hit |
| cache_status | hit_l1, hit_l2, miss, bypass, ineligible; null when the request ended before the cache step (429, guardrail block, 400; migration 0003) |
| similarity | float, L2 only |
| status_code | int |
| outcome | ok, blocked, rate_limited, overloaded, upstream_error, client_cancelled, invalid_request (another 400), error (a gateway bug, 500); the last two from migration 0003. Mapping in [design.md §9](design.md#9-observability) |
| stream | bool |
| latency_ms, ttft_ms, queue_wait_ms | int |
| tokens_in, tokens_out | int |
| guardrail_flags | jsonb (categories and actions only, never matched text) |
| error_code | text null |

No foreign keys: the append-only log outlives the tenants and keys it names. One row per authenticated chat request, written by `db/log_writer.py` (`repo.insert_request_rows`, which skips a request ID already stored). Migration 0003's downgrade deletes rows the 0001 schema cannot hold (null `cache_status`, the two new outcomes). CHECK constraints on `cache_status` and `outcome` (value sets above); `guardrail_flags` defaults to `{}` and must be a JSON object (CHECK).

Indexes: `(tenant_id, created_at DESC)` for the log view (`/admin/requests` pages and `/admin/stats` with a tenant, `db/log_queries.py`; keyset on `(created_at, id)`, no OFFSET); `(created_at)` for pruning; partial `(tenant_id, created_at) WHERE outcome <> 'ok'`. The scheduler deletes rows older than 30 days, daily, 5,000 per DELETE (one transaction each).

### Migrations (Alembic)

- Models: `proxy/src/gateway/db/models.py` (allowed values as module constants). Config: `proxy/alembic.ini`; env: `proxy/migrations/env.py` (async, URL from `DATABASE_URL`, never logged); versions: `proxy/migrations/versions/NNNN_<slug>.py` (`0001_initial_schema.py` creates the four tables). Constraint names follow a fixed naming convention (`ck_`, `uq_`, `fk_`, `pk_`, `ix_`).
- One migration per change: `cd proxy && uv run alembic revision --autogenerate --rev-id NNNN -m "..."`, then hand-review. The integration test runs `alembic check` so models and migrations cannot drift.
- **Never edit an applied migration**; write a new one. Every migration has a working downgrade.
- Migrations run as the one-off `migrate` Compose service (`alembic upgrade head`, image built from `proxy/Dockerfile`, Compose profile `migrate`) before the proxy starts; `make up` runs it after the stores are healthy, `make migrate` runs the same from WSL against `DATABASE_URL`.
- UUID primary keys where listed.

## 2. Redis 7

`maxmemory 512mb`, `maxmemory-policy volatile-lru`: only TTL'd cache keys are evicted; rate-limit state is never lost.

| Key | Type | TTL | Content |
| --- | --- | --- | --- |
| `rl:{tenant}` | hash | 2x full-refill time (`2 * burst / (rpm / 60000)` ms) | `tokens` (float), `ts` (ms); written only by `token_bucket.lua` |
| `budget:{tenant}:{yyyymmdd}` | integer | 48 h | Tokens used today (reserved + reconciled) |
| `exact:{tenant}:{ns}:{sha256}` | JSON string | `exact_ttl_seconds` | `{answer, model, usage: {prompt_tokens, completion_tokens}, created_at}` (`CachedAnswer`: answer non-empty, `model` the resolved model, `created_at` unix seconds; extra fields rejected, an invalid value is deleted on read and is a miss). Never the prompt |
| `tenant:{tenant}` | JSON string | 1 h (fresh 300 s, [ADR-017](decisions/ADR-017-auth-cache-serve-stale.md)) | Envelope `{fetched_at_ms, value}` (epoch ms of the Postgres read or admin write; anything else is a miss, deleted if unchanged and re-read); `value` is `{status, cache_ns, policy}` (`cache_ns` required, ≥ 1: an entry written before it existed fails validation, is deleted and re-read from Postgres) ([ADR-009](decisions/ADR-009-immediate-tenant-state.md)); request path fills it with compare-and-set on the read time (`WATCH`/`MULTI`: only over an older or absent entry), admin PATCH/PUT and cache flush overwrite it stamped now (under one lock, after the commit) |
| `apikey:{hash}` | JSON string | 1 h (fresh 300 s, ADR-017) | Same envelope; `value` is `{tenant_id, key_id, revoked}` (`KeyRecord`, extra fields rejected; an invalid value is a miss). Written on a Postgres hit with compare-and-set, including revoked keys; never for unknown keys. The revoke route overwrites it with a revoked record stamped now. Fresh entries are served as is; stale ones are re-read, or served while Postgres is down |

Every key includes the tenant (the key cache is keyed by hash, which maps to exactly one tenant). Redis JSON values are validated with Pydantic models on read. Key hashing rules: [design.md §4](design.md#4-cache-keys).

## 3. Qdrant collection `semantic_cache`

| Aspect | Setting |
| --- | --- |
| Vector | Size from actual embedding output (768 for nomic-embed-text); cosine |
| HNSW | `m: 0`, `payload_m: 16` (tenant-partitioned graphs; Qdrant ≥ 1.11) |
| Payload indexes | `tenant_id` keyword with `is_tenant: true`; `model`, `system_hash`, `params_hash` keyword; `ns` integer; `expires_at` integer (epoch s) |
| Payload | tenant_id, ns, model, system_hash, params_hash, prompt_norm, answer, usage, created_at, expires_at, hit_count, embedding_model |
| Point ID | UUIDv5 of the L1 key (overwrite, never duplicate) |

Rules:

- Qdrant has no TTL: every query filters `expires_at > now`; the scheduler deletes expired points every 15 min with a filter-based delete. Cleanup never replaces the retrieval-time check.
- Every search includes the tenant filter in the query. Never retrieve globally and filter in Python.
- Only prompts and answers that passed the storage policy are stored; PII requests never reach Qdrant.
- `ensure_collection()` (`cache/semantic.py`, T5.2) runs at startup: creates the collection (cosine, `EMBED_DIM`, HNSW `m: 0` / `payload_m: 16`) if missing, accepts losing a creation race (409), and (re)creates the six payload indexes (idempotent). An existing collection with another size, distance or named vectors raises `CollectionMismatchError` and is never used or changed. Whether startup then fails or runs without L2 is decided when it is wired in (T5.5).
- `search(tenant_id, ns, *, model, key: CacheKey, ...)` and `upsert(tenant_id, ns, key: CacheKey, entry, vector, ...)` take the digest and both filter hashes from one `keys.cache_key()` result, so a point can never sit at one request's ID with another's scope. `search()` filters tenant, `ns`, `model`, `system_hash` (`""` without a system message), `params_hash` and `expires_at > now` in the query (limit 3, `score_threshold`), then validates every returned payload and drops any point that is malformed or whose stored scope differs from the query (defense in depth; never served). `upsert()` writes at `point_id(tenant, ns, digest)` with `expires_at = now + ttl`, `hit_count` 0, waits for the write. Scope, hashes, vector (size, finite, non-zero), threshold, `now` and TTL are checked at runtime.
- `record_hit(tenant_id, ns, point_id, hit_count)` sets only `hit_count` to `hit_count + 1` on the point selected by ID **and** the tenant/`ns` filter (a wrong tenant updates nothing). Approximate: Qdrant has no atomic increment, so concurrent hits may count once. A `SemanticCandidate` carries the `hit_count` it was read with.
- Changing the embedding model, dimension or preprocessing → new collection (`semantic_cache_v2`) and a new sweep.

## 4. Retention and backups

| Data | Retention | Backup |
| --- | --- | --- |
| tenants, api_keys, policies | Permanent | Nightly `pg_dump -Fc`, 7 days |
| requests | 30 days | Included in dump |
| Redis | Disposable (limits, cache) | None |
| Qdrant | Disposable cache | Snapshot nightly, 7 days (convenience only) |

See [runbook.md](runbook.md#backup-and-restore).
