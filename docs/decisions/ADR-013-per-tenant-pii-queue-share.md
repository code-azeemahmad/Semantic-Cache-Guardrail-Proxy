# ADR-013: Give each tenant at most half the PII scan queue

- **Status:** Accepted (owner's choice, 2026-12-10)
- **Date:** 2026-12-10
- **Phase:** 3
- **Amends:** [ADR-010](ADR-010-pii-queue-shedding.md) (queue size default; fairness)

## Context

ADR-010 capped the PII scans in flight at `PII_QUEUE_MAX` (8), shared by all tenants, and left per-tenant fairness until it could be measured. T3.8 measured it. In `eval/guard_bench.py`, tenant A kept 8 maximum-size requests in flight while tenant B sent short prompts one at a time. B got 503 `overloaded` on 49 of 50 requests with the old pipeline, and still on 48 of 50 with the fast pipeline (ADR-012), because A held every slot.

A per-tenant share of 4 (half of 8) is also below the default rate-limit burst of 10. A redact-mode tenant that sent its full allowed burst at once would have 6 of the 10 requests shed.

## Decision

- One tenant may hold at most `max(1, PII_QUEUE_MAX // 2)` scans in flight. The runner counts them per authenticated tenant ID, never one taken from the body, and releases them in the same `finally` as the global count. A request over its tenant's share is shed like a full queue: strict `pii_mode` gets 503 `overloaded` with Retry-After 5, lenient gets a `timeout` flag.
- The `PII_QUEUE_MAX` default rises from 8 to **24**. The share is then 12, at least the default burst of 10, so a tenant's allowed burst (all at once) fits in its share; tokens refilled while those wait could add more, which the share may then shed.

## Consequences

- Measured (`eval/guard_bench.py`, A keeps 48 maximum-size requests in flight, twice the queue): with the share, B was shed on **0 of 50** and A on most of its requests beyond its 12 slots; with the share switched off, B was shed on 48 of 50. B's latency is not protected: it waits behind up to 12 of A's maximum-size scans (p95 ~410 ms, above the 80 ms target, which is for ordinary traffic).
- Typical queue wait is short because scans take about 3 ms (ADR-012).
- ADR-010's bounds scale with the queue: the worst-case wait and the stuck-worker threshold (`PII_QUEUE_MAX × GUARD_TIMEOUT_MS`) grow from 2.4 s to 7.2 s; with the scan budget, the hard bound per request is 7.5 s (was 2.7 s). They are reached only if the detector hangs or is pathologically slow; a stuck-worker threshold independent of the queue size is a possible follow-up.
- The guarantee is against one noisy tenant: two tenants each at their share together fill the queue, and a third is shed until one finishes. `PII_QUEUE_MAX` must be at least 2 (validated), or one tenant could hold every slot.
- The per-tenant map holds only tenants with a scan in flight, so it is bounded by the queue, not by the number of tenants.
- AT-8 (10 admitted requests from one tenant at once) passes on the defaults again and no longer needs its own queue setting.
- Raising a tenant's `burst` above 12 makes a same-instant burst of that size sheddable again. Keep `PII_QUEUE_MAX ≥ 2 × the largest burst`.

## Alternatives considered

- Keep the cap shared: simplest, but one tenant can take the whole guard for everyone (measured).
- Weighted or round-robin queueing per tenant: fairer under sustained load, but more code than a cap needs while scans take about 3 ms.
- Keep `PII_QUEUE_MAX` at 8 with the share: bursts of more than 4 at once from a single tenant would be shed.
