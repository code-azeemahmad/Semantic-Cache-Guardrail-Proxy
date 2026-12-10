# ADR-010: Bound the PII scan queue and shed overflow as overload

- **Status:** Accepted (owner's choice, 2026-12-10); amended by [ADR-013](ADR-013-per-tenant-pii-queue-share.md) (per-tenant share, default 24)
- **Date:** 2026-12-10
- **Phase:** 3

> Amended by ADR-013: the default below (8) is now 24 with a per-tenant half share, the hard bound is 7.5 s (not 2.7 s), and AT-8 no longer sets its own queue size.

## Context

PII detection (Presidio + spaCy `en_core_web_md`) is CPU-bound under the GIL and runs on one detector thread per process (ADR-001: one worker). One scan takes ~24 ms. Ten concurrent scans took 90–160 ms on an idle machine and longer under load. The first T3.5 runner measured `GUARD_TIMEOUT_MS` (300 ms) from the moment a request arrived. Time spent waiting behind other scans therefore counted as a guard failure, and strict tenants (`pii_mode` redact/block) got 503 `guardrail_unavailable` during ordinary bursts: AT-8 lost 0–5 of its 10 admitted requests this way. The reliability review rated this High: a capacity problem showed up as a broken guardrail, and one tenant's burst could fail another tenant's requests (a noisy neighbour on the shared thread).

## Decision

- Each app's `GuardRunner` caps the PII scans it has in flight at `PII_QUEUE_MAX` (default 8): one running plus the rest waiting for the thread. The detector itself is shared by the process and has no cap.
- A request that finds the queue full is shed at once. Strict modes get **503 `overloaded`** with Retry-After 5, a capacity error. Lenient modes (flag/off) are answered with a `timeout` flag and are never cached.
- The `GUARD_TIMEOUT_MS` budget starts only when the request's own scan starts. A timeout or exception after that is a real detector failure and keeps FM-10's behaviour (strict → 503 `guardrail_unavailable`, lenient → flag).
- Waiting for the thread is bounded at `PII_QUEUE_MAX × GUARD_TIMEOUT_MS`, the worst case if every scan ahead used its whole budget. A scan that timed out can keep running on the thread past its budget (a running job cannot be stopped), so this is a cap on waiting, not a guarantee the queue drains in time. A request still waiting after it is shed as overload too. If the thread has been on a single scan for longer than this bound, the worker is treated as stuck: new requests fail at once as `guardrail_unavailable` (strict) or a `timeout` flag (lenient) and are not queued, so a hung detector is reported as a failure rather than as overload, and no request text piles up behind it.

## Consequences

- `guardrail_unavailable` now means Presidio failed or hung. `overloaded` means "busy, retry", the same signal the upstream queue (FM-5) gives.
- Guard latency is typically `(PII_QUEUE_MAX + 1) × scan time` (~200 ms at the default). The hard bound is `PII_QUEUE_MAX × GUARD_TIMEOUT_MS + GUARD_TIMEOUT_MS` (2.7 s at the defaults), reached only when the detector hangs or is pathologically slow.
- Bursts larger than 8 that reach the guards at the same moment shed the extra requests even when the thread would have cleared them within the budget. AT-8 (10 admitted at once) therefore sets `PII_QUEUE_MAX=16` in its test settings.
- The cap is per process, not per tenant. Each request's wait is bounded, but a tenant's **availability** is not: one tenant sending a burst of large requests (stop/`response_format` text adds up to 16,000 characters of scan work that the token budget does not count) can fill every slot, so other strict tenants get 503 `overloaded` and lenient ones get unscanned, uncached answers. `guardrail_overloaded` lines carry the shed request's tenant, not the one filling the queue. Per-tenant fairness (a per-tenant in-flight share) is a candidate for later if T3.8 measurements show it matters.
- A scan whose request was already answered (fast block, cancel) frees its slot at once, even if the thread is still finishing it. The wait bound above still holds.

## Alternatives considered

- Keep one budget from request arrival: simplest, but bursts fail strict tenants with a misleading error (the problem above).
- Unbounded queue with the budget starting at scan start: no false failures, but latency grows without limit under load.
- More detector threads or processes: no gain under the GIL with one worker; a process pool adds a service-like component and ~300 MB per process (needs its own ADR).
