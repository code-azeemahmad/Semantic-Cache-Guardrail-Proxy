# ADR-019: Give each tenant at most half the model queue

- **Status:** Proposed
- **Date:** 2026-12-13
- **Phase:** 9
- **Note:** written before [ADR-020](ADR-020-shorter-model-queue.md) (`MAX_QUEUE` 2): the share below would be 1 place per tenant, and ADR-018 now fires only under sustained overload. Revisit both points before deciding.
- **Amends:** [ADR-018](ADR-018-refuse-before-auth-when-queue-full.md) (who can make the queue full)

## Context

The admission limiter (`providers/concurrency.py`, design step 9) has `MAX_INFLIGHT` (1) slots and `MAX_QUEUE` (16) waiting places, shared by all tenants. ADR-018 refuses every chat request before authentication while all 17 are taken, including requests that would have been cache hits, because no tenant is known at that point.

The tenant-isolation review of ADR-018 pointed out that this lets one tenant deny service to every other tenant. If tenant A keeps 17 slow `cache: "bypass"` requests in the queue, tenant B's repeated questions get 503, although they would be L1 hits answered in milliseconds. Before ADR-018, B's hits were still served, because hits never reach step 9. `test_chat_admission.py::test_a_full_queue_refuses_another_tenants_cache_hit` records this behaviour.

A tenant's default `burst` is 10. With the 1 s refill, a tenant can keep the queue full on its own. Two keys or two tenants make this easier still.

ADR-013 solved the same problem for the PII scan queue with a per-tenant share of half the queue. It measured the effect: B was shed on 0 of 50 requests with the share, and on 48 of 50 without.

## Decision

- **Share.** One tenant may hold at most `max(1, (MAX_INFLIGHT + MAX_QUEUE) // 2)` admission places, running and waiting together. With the defaults that is 8 of 17.
  - Counted per authenticated tenant ID, never an ID from the request body.
  - Released in the same place as the global count: the slot release, or the `finally` of a wait that was cancelled or timed out.
  - The per-tenant map holds only tenants with a place, so its size is bounded by the queue.
- **Refusal.** A request over its tenant's share gets 503 `overloaded` with `Retry-After: 5`, the same as a full queue (FM-7, and as ADR-013 does). It is logged with `admission_reason=tenant_share` and counted in `admission_rejected_total{reason="tenant_share"}`.
- **Where it is checked.**
  - Authoritatively in `AdmissionLimiter.acquire(tenant_id)` at step 9.
  - Also by a counter-only check at the start of `run_chat`, right after authentication and before the rate limit and guardrails. A tenant over its share then pays only for auth. The orchestrator stays the only module that knows the step order.
- **ADR-018 stays.** While the whole queue is full, which now takes at least two tenants, every chat request is still refused before auth.

## Consequences

- One tenant can no longer fill the queue, so the ADR-018 refusal no longer blocks other tenants' cache hits because of a single noisy tenant. B's model calls still wait behind up to 8 of A's in arrival order.
  - **Assumption:** with a measured miss p95 of 5.5 s (`make bench`), that can approach `QUEUE_TIMEOUT_S` (10 s).
- **Single-tenant floods lose ADR-018's free refusal.** In a flood from one tenant, like `loadtest/overload.js`, the tenant reaches its share before the queue is full. Its excess requests are then refused after the key lookup, not before it.
  - The py-spy profile put 36% of the event loop's time in that lookup under overload, so this could bring back part of the stall ADR-018 removed.
  - Rerun AT-6 to measure this. Add a two-tenant variant of the overload script that measures B's cache hits while A floods.
- **Bursts.** A same-instant burst of more than 8 misses from one tenant has the excess shed (the default burst is 10).
  - **Assumption:** most of that excess would time out in the queue anyway, since 8 calls of several seconds each already exceed 10 s with one slot.
- The guarantee is against one noisy tenant only. Two tenants at their share fill the queue, and ADR-018 then refuses everyone, as now.
- **Revisit** if a single-tenant flood brings back event-loop stalls over AT-6's bounds. A cheaper post-auth path would be the answer then, for example an in-process principal cache. That would need its own ADR, because it interacts with key revocation (ADR-017).

## Alternatives considered

- **Keep ADR-018 as accepted, with no share.** Simplest, and keeps the free refusal for every flood. But one tenant can block all tenants' cache hits during overload, which this project's tenant isolation is meant to prevent.
- **429 instead of 503 for the share refusal.** It would tell a tenant that the limit is its own. But CLAUDE.md reserves 429 for rate limits and budgets and 503 for capacity, and ADR-013 sheds its tenant share as 503. Clients retry both.
- **Check only at step 9.** Less code, but every refused request pays for the rate limit and guardrails on the event loop. That is the cost measured in T9.2 runs 1 and 2.
- **Probe L1 before the ADR-018 refusal so hits are still served.** Needs the tenant, so it needs auth first. That removes the reason for refusing before auth.
- **Weighted or round-robin queueing per tenant.** Fairer under sustained load, but more code than a cap. ADR-013 made the same call.
