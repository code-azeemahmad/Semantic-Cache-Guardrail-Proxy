# ADR-007: Similarity threshold choice

- **Status:** Proposed (finalize after Phase 8)
- **Date:** 2026-12-10
- **Phase:** 8

## Context

Cosine similarity with `nomic-embed-text` is not equivalence: "Is the refund window 30 days?" and "Is it 60 days?" embed almost identically. The target is ≤ 2% wrong-hit rate on the labeled near-miss set.

## Decision (provisional)

Start at **0.90** with the mismatch guard on and the verifier off (`verify_band = 0.0`). Replace with the sweep result.

## To be filled after Phase 8

| Item | Value |
| --- | --- |
| Chosen threshold | |
| Hit rate (duplicates) | |
| Wrong-hit rate (QQP non-duplicates) | |
| Wrong-hit rate (near-misses) | |
| Wrong hits as share of eligible requests | |
| Guard on vs off at that threshold | |
| Verifier enabled? Band? Latency cost? | |
| Dataset seed / commit | |

## Consequences

Threshold is a per-tenant policy (CHECK 0.5–1.0); the default changes via migration. Any embedding change requires a new collection and a new sweep.
