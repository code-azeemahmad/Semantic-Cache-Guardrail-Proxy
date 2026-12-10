# ADR-008: Qdrant over pgvector

- **Status:** Accepted
- **Date:** 2026-12-10
- **Phase:** 5

## Context

The L2 cache needs low-latency filtered vector search with strict per-tenant filtering on every query, inside a 250 ms budget that also includes the embedding call.

## Decision

Use Qdrant (≥ 1.11) with tenant-partitioned HNSW (`m: 0`, `payload_m: 16`, `tenant_id` payload index with `is_tenant: true`) and payload indexes for every filter field.

## Consequences

- Filtered search per tenant is a first-class feature; the cache store is separate from the system of record, so it can fail open and be disposable.
- One more service to run and monitor; no TTL, so expiry is enforced by query filter plus scheduler cleanup.

## Alternatives considered

- pgvector in the existing Postgres: one less service, but puts cache traffic on the source of truth and makes the cache harder to treat as disposable; filtered ANN per tenant is less direct.
