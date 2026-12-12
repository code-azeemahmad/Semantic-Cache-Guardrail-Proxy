# ADR-017: Auth cache serves stale entries while Postgres is down

- **Status:** Accepted
- **Date:** 2026-12-12
- **Phase:** 7 (closes OD-11, raised in T7.8)

## Context

Every `/v1` request resolves its key (`apikey:{hash}`) and tenant state (`tenant:{id}`) through Redis, with Postgres behind it (design.md steps 2–3, ADR-009). Until now an entry lived a fixed 300 s from the Postgres read that filled it, and a hit did not extend it. In the T7.8 drill, a hits-only run whose key entry expired during a 98 s Postgres outage got 6 × 503 `auth_unavailable`. A Postgres outage therefore became an outage for every key within 5 minutes, even though Redis still held a perfectly good record.

The fixed TTL had a purpose. If an admin's revocation (or suspension) commits in Postgres but the Redis overwrite fails, the admin gets a 503 and is told to retry (FM-2b), and the old record could apply for up to 300 s.

## Decision

- **One entry per key or tenant, stamped with when it was read.** Redis stores `{"fetched_at_ms": <epoch ms>, "value": {...}}` and keeps it for 1 h (`AUTH_CACHE_STALE_S`). An entry is **fresh** for 300 s (`AUTH_CACHE_FRESH_S`), measured from the Postgres read that produced it or from the admin write that replaced it (pure `auth/freshness.py`).
- **Fresh hit:** served; Postgres is not asked.
- **Stale hit, Postgres up:** re-read, written back and served from Postgres. A revocation or suspension therefore still reaches every request within 300 s whenever Postgres can answer, so the FM-2b bound is unchanged.
- **Stale hit, Postgres down:** the stale value is served and `key_served_stale` / `tenant_served_stale` is logged with `age_s`. After a failed Postgres read, stale entries are served for 5 s (`DIRECTORY_RETRY_S`) without asking Postgres again, so a hung database (2 s connect timeout) does not slow every request.
- **No entry, Postgres down:** 503 + `Retry-After`, as before. An unknown key is never cached.
- **Write-back is compare-and-set on the read's start time** (`WATCH`/`MULTI`, replacing `SET NX`). It writes only when there is no entry or the stored one is older. A put that collides with another writer is dropped, so a stamp never moves back. Admin writes (revoke, status, policy, flush) overwrite unconditionally after the commit and stamp the current time, so a Postgres read that started before them can never replace them.
- An entry that is not an envelope (the old bare JSON) is a miss. It is deleted only if it is unchanged since it was read (compare-and-delete) and is then re-read from Postgres. No migration is needed.

## Consequences

- A Postgres outage up to about an hour is invisible to keys and tenants seen in the hour before it (measured: test `test_postgres_down_past_the_fresh_window_still_authenticates_a_known_key`, and the live drill in progress.md).
- **Risk accepted.** If a revocation's Redis overwrite failed (the admin already got a 503 telling them to retry) **and** Postgres then goes down, the old record can be served for up to 1 h instead of 300 s. Both stores have to fail around the same admin call, and the admin was told about the first failure. A suspended tenant stays suspended through an outage for the same reason, because the stale value is whatever was last read.
- Each stale-served request logs one warning per store. That is noisy during a long outage, but it marks exactly the window in which a revocation might not apply.
- The ordering guarantee is per Redis key and holds across processes. The `_tenant_state_lock` in `api/admin.py` still assumes one process (ADR-001).
- If the wall clock moves back, entries stamped "in the future" are never fresh and never replaced by a write-back until they expire (≤ 1 h). In that window every request reads Postgres. That is slower, but never wrong.
- Revisit if keys must die within a hard bound even when both stores fail. That would mean shortening `AUTH_CACHE_STALE_S`, or a revocation list held in the proxy's memory.

## Alternatives considered

- **Keep the fixed 300 s TTL.** It kept the tighter bound in the double-failure case, but every key failed within 5 minutes of any Postgres outage (T7.8).
- **Sliding TTL (a hit extends the entry).** A busy revoked key whose overwrite failed would stay valid for as long as it kept being used, even with Postgres up. This was rejected because it removes the bound entirely.
- **Two Redis keys (fresh copy + stale backup).** A revocation would have to overwrite both. If only one write landed, the other copy would undo it, so this was rejected for having two copies to keep consistent.
- **Lua compare-and-set.** It would be atomic in one round trip, but the unit tests run on fakeredis without Lua, and the write-back is off the hot path (only on a miss or stale hit). `WATCH`/`MULTI` gives the same guarantee.
