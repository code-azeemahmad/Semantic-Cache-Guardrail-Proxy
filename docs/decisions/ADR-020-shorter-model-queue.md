# ADR-020: Shorter model queue (MAX_QUEUE 2, QUEUE_TIMEOUT_S 6); refuse before auth only under sustained overload

- **Status:** Accepted (owner's choice, 2026-12-13)
- **Date:** 2026-12-13
- **Phase:** 9
- **Changes:** defaults in [design.md](../design.md) §1 step 9 and the settings table (`MAX_QUEUE` 16 → 2, `QUEUE_TIMEOUT_S` 10 → 6). Narrows [ADR-018](ADR-018-refuse-before-auth-when-queue-full.md); affects [ADR-019](ADR-019-per-tenant-admission-share.md).

## Context

AT-6 requires that no request takes more than 12 s at 50 VUs. The admission defaults were set in `design.md`, not in an ADR: `MAX_INFLIGHT` 1, `MAX_QUEUE` 16, `QUEUE_TIMEOUT_S` 10.

**Measured** (`make bench`, idle host): a miss takes p50 3.1 s and p95 5.5 s.

The defaults conflict with the 12 s bound on their own:
- A request may wait 10 s for the slot and then run a model call. Any request that waited more than about 7–9 s therefore ends after 12 s, however fast the host is. T9.2 run 1 had 7 answers over 12 s.
- With one slot and about 3 s per call, 16 waiters are about 48 s of work against a 10 s timeout. Most waiters can only time out, each after paying for auth, rate limiting and guardrails on the event loop.
  - Run 4 had 647 queue timeouts (median 7.3 s, max 29.9 s) against 2 answers.
  - Run 3 had 429 queue timeouts against 1 answer.
- **Assumption:** with a healthy host, a 16-place queue serves about 3–4 waiters within the timeout and turns the rest into slow 503s, not served answers.

## Decision

- Default `MAX_QUEUE` = **2** and `QUEUE_TIMEOUT_S` = **6**. `MAX_INFLIGHT` stays 1, matching `OLLAMA_NUM_PARALLEL=1`.
- **Worst case for an admitted request:** 6 s waiting plus a p95 call of 5.5 s = 11.5 s, under the 12 s bound. The steps before admission must stay well under 0.5 s, and nothing enforces that. So the 12 s bound holds only for requests with all of these:
  - the cache bypassed, or an L2 lookup within its 250 ms;
  - no verifier (`verify_band` 0, the default; the verifier alone may take 1.5 s);
  - a PII scan that does not wait (normally about 3 ms; up to 7.2 s if the detector is stuck, ADR-013);
  - a short answer (TTFT and total timeouts are 20 s and 120 s).

  AT-6 (`overload.js`: cache bypassed, `max_tokens` 8) tests exactly that case. A deadline counted from the request's start would enforce the bound for every request. It is a possible follow-up, not part of this decision.
- **Rule for later changes:** keep `QUEUE_TIMEOUT_S + miss p95 < 12 s` and `MAX_QUEUE ≈ QUEUE_TIMEOUT_S / miss p50`. Recheck both when the model or the host changes, and record the numbers.
- Both remain settings, so a deployment with a faster model can raise them.
- **ADR-018 narrowed to sustained overload.** The early refusal before auth now needs two conditions at once:
  - the queue is full;
  - the overload has been confirmed: a request got past auth and was refused at step 9 for a full queue, and no check has found room since.

  Only a refusal at step 9 arms it. A queue timeout or a waiter that leaves does not. The first early check that finds room disarms it. There is no timer.
  - A spike that only fills the 3 places never arms it.
  - In a flood it stays armed for as long as the queue stays full. Each time a place frees, requests pass the check until one refills the queue and the next is refused at step 9.
  - The start of each overload is logged once (`admission_overload_started`), so it is visible how often ordinary traffic arms it.
- **Revised the same day after the reliability review.** The first version armed the refusal for 5 s after each refusal at step 9. An event-loop stall of 5 s or more (7–10 s stalls were measured in T9.2) let that window lapse while the queue was still full. All the requests buffered during the stall would then pass the check and pay for auth together, the herd ADR-018 exists to prevent. Arming until a check finds room has no such gap.

## Consequences

- **Faster refusals.** Excess traffic gets the fast 503 (`queue_full`, or `queue_full_early` before auth) instead of waiting up to 10 s to be refused. That means fewer `queue_timeout` responses and less wasted work on the event loop. AT-6 has to be rerun to confirm this.
- **The queue is full at 3 requests instead of 17.** Unchanged, ADR-018 would have refused every tenant's cache hits whenever three misses were in flight. With the narrowing, a spike that only fills the queue serves hits and checks keys as usual, and a 4th concurrent miss gets the ordinary 503 at step 9.
  - That refusal arms the early refusal until a check finds room, which is at most until the call in the slot ends. During that time other tenants' cache hits are refused too, as before.
  - A single noisy tenant can still trigger this by keeping more than 3 misses in flight. ADR-019 remains the answer to that.
- **Some refused requests pay for auth again.** In a flood, each freed place lets the requests that arrive before it is refilled through auth, rate limiting and guardrails, and one of them is refused at step 9. That is about one model call apart, a few requests each time. ADR-018 alone had the same leak at each freed place. AT-6 has to show whether it matters.
- **ADR-019's share would be one place per tenant** (`max(1, 3 // 2)`). A tenant's second concurrent miss would be refused while its first is queued. ADR-019 needs revisiting if both are accepted.
- **Bursts of misses.** A same-instant burst of 10 misses from one tenant gets 3 places (1 running, 2 waiting) and 7 fast 503s, where today the 7 would mostly wait 10 s and then time out. Repeat questions are still answered from the cache, outside the queue.
- **Tests that must change with the defaults:**
  - `test_config.py` (the default values);
  - `tests/integration/test_phase6_exit.py`, where 1 + 16 = 17 served out of 30 becomes 1 + 2 = 3 served;
  - the AT-8 test, `tests/integration/test_phase2_exit.py`. It sends 10 admitted requests at once to a fake model on the default queue, so with 3 places some could be shed at admission. It tests the rate limiter, so it should pin a queue large enough for its burst, as the Phase 6 test does for the PII share.
- **Bound per request.** The PII wait (up to 7.2 s if the detector hangs, ADR-013) still adds to the worst case. Normal scans take about 3 ms (ADR-012).
- **Alert.** With 2 places a full queue is ordinary load, so the "model queue full for 2 min" alert now watches refusals for a full queue (`admission_rejected_total`), not `queue_depth / queue_capacity`.
- **Revisit** if AT-6 still fails with a healthy host, or if a different `PRIMARY_MODEL` changes the miss latency.

## Alternatives considered

- **Keep 16 / 10 and relax AT-6.** For example, exempt requests that waited in the queue from the 12 s bound. That keeps the measured slow 503s and the wasted pre-admission work, and hides the conflict instead of fixing it.
- **`QUEUE_TIMEOUT_S` 6 with `MAX_QUEUE` 16.** Fixes the 12 s bound, but most of the 16 waiters would still time out after 6 s, having paid for steps 2–8.
- **`MAX_QUEUE` 0 (no waiting).** The lowest latency, but every concurrent miss beyond the one running is refused. Two users asking new questions at the same moment would see a 503.
- **`MAX_QUEUE` 3–4 with `QUEUE_TIMEOUT_S` 6.** Close to this decision. Two waiters at about 3 s each already fill the 6 s timeout, so more places mostly add timeouts.
