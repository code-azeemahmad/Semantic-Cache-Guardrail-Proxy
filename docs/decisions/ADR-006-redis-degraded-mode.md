# ADR-006: Redis failure means degraded mode

- **Status:** Accepted
- **Date:** 2026-12-10
- **Phase:** 2, 6

## Context

Redis holds rate buckets, budgets, the L1 cache and the API-key lookup cache. Failing closed on a Redis outage would take down the whole gateway for a dependency that is not the source of truth.

## Decision

When Redis raises: use a conservative in-memory token bucket per tenant (one process, ADR-001), skip L1 and daily budgets, look up keys in Postgres. Log a warning, expose degraded state on `/readyz`, alert when degraded mode is on. Recover automatically without a restart.

## Consequences

- Availability is preserved; limits are approximate and budgets unenforced during the outage.
- If both Redis and Postgres are down, `/readyz` returns non-200 and only previously validated keys can work.

## Alternatives considered

- Fail closed: safest, but a cache/limiter outage becomes a full outage.
