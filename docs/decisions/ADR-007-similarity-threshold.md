# ADR-007: Similarity threshold choice

- **Status:** Accepted
- **Date:** 2026-12-10 (proposed); 2026-12-13 (accepted after the Phase 8 sweep)
- **Phase:** 8

## Context

Cosine similarity with `nomic-embed-text` is not equivalence: "Is the refund window 30 days?" and "Is it 60 days?" embed almost identically. The target is ≤ 2% wrong-hit rate on the labeled near-miss set (AT-9). The provisional default was **0.90** with the mismatch guard on and the verifier off (`verify_band = 0.0`).

Phase 8 measured it ([evaluation.md](../evaluation.md), [`eval/report/report.md`](../../eval/report/report.md)): 1,000 QQP duplicates and 1,000 non-duplicates (seeded sample), 180 hand-written near-misses and 62 paraphrases (30 and 12 of them held out, written before the guard change), thresholds 0.80–0.98, guard off and on, and verifier bands around the rule's pick.

## Decision

Keep the default **`similarity_threshold = 0.90`**, guard on, verifier off (`verify_band = 0.0`). No migration: the server default in `policies` is already 0.90.

The evaluation.md §3 rule (highest QQP-duplicate hit rate with near-miss wrong hits ≤ 2%) picks **0.88**. The owner chose 0.90 for margin: at 0.88 the near-miss rate (1.7%) sits one step from the limit, and 0.87 is already over it (2.2%). Three wrong hits out of 180 is a small count to stake the limit on, and the held-out set and the remaining leaks (debit/credit swapped at 0.979, normal/abnormal at 0.958) show the guard misses kinds of near-miss the hand-written set covers thinly. A tenant that wants more hits can lower its own threshold (per-tenant policy, CHECK 0.5–1.0).

## Results (guard on, verifier off)

| Item | 0.90 (adopted) | 0.88 (rule's pick) |
| --- | --- | --- |
| Hit rate, QQP duplicates | 39.8% (398/1,000) | 45.5% (455/1,000) |
| Hit rate, hand-written paraphrases | 62.9% (39/62) | 72.6% (45/62) |
| Wrong-hit rate, QQP non-duplicates | 8.2% (82/1,000) | 9.2% (92/1,000) |
| Wrong-hit rate, near-misses (≤ 2%) | **1.1% (2/180)** | 1.7% (3/180) |
| Wrong hits as share of eligible requests | 3.8% | 4.2% |

QQP non-duplicates are noisy labels (many are related questions with the same answer), so the near-miss set is the gate and the QQP non-duplicate rate is reported, not targeted.

| Item | Value |
| --- | --- |
| Guard on vs off at 0.90 | Off: duplicates 56.0%, near-misses 49.4% (89/180), QQP non-duplicates 13.4%. The guard costs 16 points of duplicate hits and removes 87 of 89 near-miss wrong hits |
| Verifier | Not enabled. qwen2.5:0.5b, 594 calls: p50 348 / p95 630 ms on its own 1.5 s deadline. The best verifier setting within the 2% limit (0.85, band 0.05) hits 40.0% of duplicates, below 0.88 without it; at 0.90 it would add latency for no gain |
| Latency (T8.4, 200 requests) | p50/p95: HIT-L1 26/64 ms, HIT-L2 216/288 ms, MISS 3,054/5,465 ms; AT-7 passes (19.0x) |
| Dataset | Seed 20261212; QQP `nyu-mll/glue` qqp train at revision `bcdcba79d07bc864c1c254ccfcedcce55bcc9a8c`; manifest sha256 `92afeed1…4b27`; hand-written pairs as of commit 69b8858 (held-out) and 194d135 (guard change, re-sweep) |
| Models | `nomic-embed-text` (768-d, `search_query: ` prefix), NER `en_core_web_md`, Ollama 0.40.17; i7-1355U, WSL2 5.8 GiB |

## Consequences

- The threshold is a per-tenant policy (CHECK 0.5–1.0); a future default change goes through a migration. Any embedding model, prefix, normalization or guard change requires a new sweep (`make eval`), and an embedding change a new collection.
- **The L2 deadline lowers the hit rate in practice.** In T8.4, 28% of L2 lookups exceeded `L2_TIMEOUT_MS` (250 ms; the embedding alone is p95 232 ms on this CPU), and a timed-out miss stores no vector, so only 21 of 62 paraphrases hit L2 against the 39 this ADR's sweep predicts. Whether to raise the budget is left to [ADR-015](ADR-015-l2-budget-startup-and-ner.md), after a comparison run on a machine that is not swapping (open item in [README](README.md)).
- Known false rejections at 0.90 (lost hits, not wrong answers): "15 percent" vs "15%", "30 days" vs "thirty days", possessive vs article ("the" / "your newsletter"), "convert to" vs "turn into", "tallest" vs "highest" (report §8).
