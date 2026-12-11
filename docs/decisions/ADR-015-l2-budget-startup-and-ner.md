# ADR-015: The L2 verifier gets its own deadline; L2 starts off on failure; NER from a second SPACY_MODEL copy

- **Status:** Accepted (owner's choice, 2026-12-11)
- **Date:** 2026-12-11
- **Phase:** 5
- **Amends:** [design.md §1 step 8 and §5](../design.md#5-semantic-cache-decision) (L2 budget), [failure-modes.md](../failure-modes.md) FM-1, FM-9, FM-9b

## Context

design.md put the whole L2 step, "embed → Qdrant → mismatch guard → optional verifier", inside `L2_TIMEOUT_MS` (250 ms). The verifier (T5.4, qwen2.5:0.5b on this CPU) takes p50 ~340 ms and p95 ~610 ms when it runs alone, so inside that deadline it would be cancelled on nearly every call and could never accept a candidate. The verifier model is also `FALLBACK_MODEL`. Ollama runs one request per model, and verifier calls sit outside `MAX_INFLIGHT`.

Two other T5.5 choices had been left open:
- What startup does when Qdrant is down, or when the collection exists with another vector size or distance (`CollectionMismatchError`).
- Where the mismatch guard's named entities come from. The PII scan runs spaCy without neural components (ADR-012), and without entities every candidate is `uncertain`, so every one would be a miss.

## Decision

- **Budget.** `L2_TIMEOUT_MS` covers embed + Qdrant search + NER + mismatch guard. If the tenant's `verify_band > 0` and the best surviving candidate is borderline, one verifier call follows with its own 1.5 s deadline. There is at most one verifier call per request and at most one in the process at a time. A second concurrent call is not queued; it is a miss (`verify:busy`). Phase 6 adds two more skips: while the breaker is not closed, and while the admission queue is non-empty.
- **Startup.** `ensure_collection` failing for any reason (Qdrant unreachable, slow, or a collection mismatch) never stops the gateway. It logs `l2_unavailable` with the error class and runs with L1 only. A Qdrant failure on a search or a write after startup (the collection may have been dropped with its volume) turns L2 off the same way. While L2 is off, requests skip it at once, and `ensure_collection` is retried as one background task (bounded by 10 s, never inside a request) at most every 30 s, so L2 comes back once Qdrant does or the operator fixes the collection.
- **No L2 for `pii_mode=off`.** Such a tenant's prompts are never scanned, and the L2 payload stores the prompt text (`prompt_norm`), unlike L1's digest. L2 is neither read nor written for these tenants; L1 still is. Found by the T5.5 PII audit.
- **NER.** A second copy of `SPACY_MODEL` is loaded with every component except `ner` excluded (not loaded). It runs on its own single thread, separate from the PII scan's thread, and only when L2 has a candidate. A text over 2,000 characters is not sent to NER: it counts as `uncertain`, a miss, so one long prompt cannot hold the shared thread (a job already running is not cancelled by the deadline). Measured: ~6 ms for a pair of short prompts, 3.6 s to load.

## Consequences

- A verified L2 hit costs ~0.4–1.5 s, above the HIT-L2 p95 target (< 150 ms, AT-7). AT-7 is measured with `verify_band = 0`, the default. Phase 8 decides whether the verifier is ever worth enabling: on the T5.3 eval pairs it accepted 6/20 paraphrases and 3/46 near-misses.
- With Qdrant down, requests skip L2 without waiting once one search or write has failed; the first failing request pays up to `L2_TIMEOUT_MS`. L2 is skipped, never an error.
- Prompts over 2,000 characters never get an L2 hit (they can still be written, and still hit L1).
- A collection mismatch is visible only in the logs and in `/readyz` (`qdrant: degraded`, `detail.qdrant` names the error class; T6.6). Nothing fails loudly, by choice.
- Memory: the NER copy adds 38 MB of RSS on top of the PII copy (measured: 379 → 417 MB). Sharing one pipeline would save that, but every PII scan would pay for NER again, which ADR-012 removed.
