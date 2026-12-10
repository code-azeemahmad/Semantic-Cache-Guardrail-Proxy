# Data design

PostgreSQL holds four tables, Redis holds counters, the exact cache and the key cache, and Qdrant holds one collection for the semantic cache. Raw prompts are never stored (an optional redacted-prompt column may exist in dev only).

## 1. PostgreSQL 16

### tenants

| Column | Type | Notes |
| --- | --- | --- |
| id | uuid PK | |
| name | text unique | |
| status | text | `active` or `suspended` |
| cache_ns | integer default 1 | Increment to flush the tenant's cache |
| created_at | timestamptz | |

### api_keys

| Column | Type | Notes |
| --- | --- | --- |
| id | uuid PK | |
| tenant_id | uuid FK → tenants, ON DELETE CASCADE, indexed | |
| key_hash | char(64) unique | HMAC-SHA256 hex |
| prefix | varchar(12) | 8-char display prefix |
| name | text | |
| created_at | timestamptz | |
| last_used_at | timestamptz | Updated at most once per minute |
| revoked_at | timestamptz null | |

### policies

One row per tenant (PK/FK `tenant_id`). Modes that weaken protection (`off`) must be explicit, never defaults.

| Column | Default | Constraint / notes |
| --- | --- | --- |
| rpm | 60 | Bucket refill rate |
| burst | 10 | Bucket capacity |
| daily_token_budget | 200000 | |
| max_prompt_tokens | 3000 | Fits `OLLAMA_CONTEXT_LENGTH=4096` with room for the answer |
| pii_mode | `redact` | off, flag, redact, block |
| injection_mode | `flag` | off, flag, block |
| banned_patterns | `{}` text[] | |
| cache_enabled | true | |
| semantic_enabled | true | |
| similarity_threshold | 0.90 | CHECK 0.5–1.0; final default from [ADR-007](decisions/ADR-007-similarity-threshold.md) |
| verify_band | 0.0 | Verifier off |
| max_cache_temperature | 0.3 | |
| exact_ttl_seconds | 3600 | **DA-2** (plan had a single `cache_ttl_seconds` 86400) |
| semantic_ttl_seconds | 86400 | **DA-2** |
| output_mode | `streaming` | **DA-3**: streaming, buffered |
| updated_at | timestamptz | |

### requests (append-only log)

| Column | Notes |
| --- | --- |
| id | bigint identity PK |
| request_id | uuid unique |
| client_request_id | uuid null, not unique. The client's `X-Request-Id` if it was a valid UUID (correlation only; retries repeat it) |
| tenant_id, api_key_id | uuid |
| created_at | timestamptz |
| model_requested, model_used | `model_used` null on cache hit |
| cache_status | hit_l1, hit_l2, miss, bypass, ineligible |
| similarity | float, L2 only |
| status_code | int |
| outcome | ok, blocked, rate_limited, overloaded, upstream_error, client_cancelled |
| stream | bool |
| latency_ms, ttft_ms, queue_wait_ms | int |
| tokens_in, tokens_out | int |
| guardrail_flags | jsonb (categories and actions only, never matched text) |
| error_code | text null |

Indexes: `(tenant_id, created_at DESC)` for the log view; `(created_at)` for pruning; partial `(tenant_id, created_at) WHERE outcome <> 'ok'`. The scheduler deletes rows older than 30 days.

### Migrations (Alembic)

- One migration per change; autogenerate, then hand-review.
- **Never edit an applied migration**; write a new one. Every migration has a working downgrade.
- Migrations run as the one-off `migrate` Compose service (`alembic upgrade head`) before the proxy starts.
- UUID primary keys where listed.

## 2. Redis 7

`maxmemory 512mb`, `maxmemory-policy volatile-lru`: only TTL'd cache keys are evicted; rate-limit state is never lost.

| Key | Type | TTL | Content |
| --- | --- | --- | --- |
| `rl:{tenant}` | hash | 2x refill time | `tokens`, `ts` (ms) |
| `budget:{tenant}:{yyyymmdd}` | integer | 48 h | Tokens used today (reserved + reconciled) |
| `exact:{tenant}:{ns}:{sha256}` | JSON string | `exact_ttl_seconds` | `{answer, model, usage, created_at}` |
| `apikey:{hash}` | JSON string | 300 s | `{tenant_id, key_id, revoked}` |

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
- `ensure_collection()` runs at startup and validates the embedding dimension.
- Changing the embedding model, dimension or preprocessing → new collection (`semantic_cache_v2`) and a new sweep.

## 4. Retention and backups

| Data | Retention | Backup |
| --- | --- | --- |
| tenants, api_keys, policies | Permanent | Nightly `pg_dump -Fc`, 7 days |
| requests | 30 days | Included in dump |
| Redis | Disposable (limits, cache) | None |
| Qdrant | Disposable cache | Snapshot nightly, 7 days (convenience only) |

See [runbook.md](runbook.md#backup-and-restore).
