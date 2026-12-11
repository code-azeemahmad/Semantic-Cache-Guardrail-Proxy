# Evaluation

The semantic cache is only worth having if it is measured. This document defines the dataset, sweep, latency benchmark and report. Phase 8 produces `eval/report/report.md` and the final [ADR-007](decisions/ADR-007-similarity-threshold.md).

## 1. Dataset (`eval/build_dataset.py`)

| Set | Size | Source | Role |
| --- | --- | --- | --- |
| Duplicates | 1,000 pairs | QQP, fixed seed | Sanity check (QQP means same intent, not same answer) |
| Non-duplicates | 1,000 pairs | QQP, fixed seed | Sanity check |
| Near-misses | ~150 pairs | Hand-written: numbers, negations, entities, comparatives, dates | **Decisive test** |
| Domain paraphrases | ~50 pairs | Hand-written | Realistic hits |

Stored under `eval/data/` with the seed recorded. Near-miss and paraphrase files are versioned; add a case with the `/mismatch-case` skill. Seeded in T5.3 from the mismatch unit table: `near_misses.jsonl` (46) and `paraphrases.jsonl` (20), fields `a`, `b`, `label`, `category`, `source`; Phase 8 grows them to ~150 / ~50.

## 2. Threshold sweep (`eval/sweep.py`)

- Thresholds 0.80 to 0.98 in 0.01 steps.
- Configurations: mismatch guard off; mismatch guard on; best setting with verifier on (`verify_band > 0`).
- Embeddings with the exact production preprocessing (`search_query: ` prefix, same normalization, `EMBED_MODEL`).
- Metrics per threshold:
  - hit rate = accepted duplicates / duplicates
  - wrong-hit rate = accepted non-duplicates / non-duplicates (reported separately for QQP and near-miss sets)
  - wrong hits as a share of all eligible requests
- Output: CSV plus a hit-rate vs wrong-hit-rate chart (matplotlib) in `eval/report/`.
- Reproducible: same seed → same numbers.

## 3. Choosing the threshold

Pick the threshold with the highest hit rate whose near-miss wrong-hit rate is ≤ 2% with the guard on. Record the choice, hit rate at that point, and whether the verifier earned its latency in ADR-007, then update the `similarity_threshold` default via a migration if it changes from 0.90.

## 4. Latency benchmark (`eval/latency_bench.py`)

200 requests through the real proxy against real Ollama; p50 and p95 for HIT-L1, HIT-L2, MISS. List hardware. Answers: is an L2 hit actually worth its embedding cost on this machine (AT-7: L2 hit p95 ≥ 10x faster than miss p95)?

## 5. Report (`eval/report/report.md`)

Sections: setup (models, versions, hardware, seed), dataset summary, sweep chart, table around the chosen threshold, guard on/off comparison, verifier result, latency table, chosen threshold and justification, known failure examples, how to reproduce. The README Results table is filled from it.

## 6. Re-run triggers

Any change to the embedding model, dimension, preprocessing or mismatch guard; monthly dependency updates; a new Qdrant collection.

## 7. Bonus (after MVP)

Benchmark `phi4-mini` against `qwen2.5:3b` and `llama3.2:3b` on your own prompts and add it to the report.
