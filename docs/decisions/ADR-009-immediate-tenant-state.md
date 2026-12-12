# ADR-009: Tenant status and policy take effect on the next request

- **Status:** Accepted (owner's choice, 2026-12-10); amended by [ADR-017](ADR-017-auth-cache-serve-stale.md) (entries fresh 300 s, kept 1 h, compare-and-set write-back instead of SET NX)
- **Date:** 2026-12-10
- **Phase:** 2

## Context

Design step 3 loaded the policy through a 30 s in-process cache. T2.4 added `PATCH /admin/tenants/{id}` (suspend) and `PUT .../policy`, and the T2.4 tenant-isolation review (High) found that nothing on `/v1` reads `tenants.status`: a suspended tenant keeps full service. With the 30 s cache it would still be served for up to 30 s after suspension, and a tightened policy (e.g. `pii_mode=block`) would lag the same way. Key revocation already takes effect immediately (T2.3/T2.4: Redis entry overwritten by the admin route, request-path write-backs use SET NX).

## Decision

Load tenant status and policy per request with the same pattern as API keys, and no in-process cache:

- Redis `tenant:{tenant_id}` (JSON: status + policy, 300 s TTL) is read on every request; on a miss, Postgres (tenant joined with policy) is read and written back with SET NX.
- `PATCH /admin/tenants/{id}` and `PUT /admin/tenants/{id}/policy` overwrite the entry (no NX) after the Postgres commit, retrying briefly, else 503 (like revocation).
- Suspended → 403 `tenant_suspended`. A tenant or policy row that does not exist → fail closed (401, as for an unknown key), never code defaults.
- Outages as FM-2/FM-3: Redis down → Postgres; Postgres down → cached entries only; neither → 503.

## Consequences

- Suspension and policy edits apply on the next request; one extra Redis GET per request (sub-millisecond on localhost, to be measured with the miss overhead in Phase 8).
- No in-process state to invalidate, which also suits ADR-001 (one worker) staying simple if that ever changes.
- Revisit if the per-request GET shows up in the miss-overhead p95 (< 60 ms target): an in-process cache keyed by a per-tenant version would then be the next step.

## Alternatives considered

- 30 s in-process cache as designed: simplest, but suspension and policy tightening lag up to 30 s.
- In-process cache checking a Redis version counter: immediate, but two mechanisms instead of one.
- Folding policy loading into T2.6/T2.8: leaves suspension unenforced longer.
