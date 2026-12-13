---
name: eval-sweep
description: Run the semantic-cache threshold sweep and latency benchmark, regenerate the eval report and chart, and update ADR-007 and the README results. Use after changes to the embedding model, preprocessing, mismatch guard or dataset, or for Phase 8.
disable-model-invocation: true
---

# Evaluation sweep

Spec: `docs/evaluation.md`. Requires real Ollama in WSL2 (ADR-016) with `EMBED_MODEL` and `VERIFIER_MODEL`. The sweep needs no stores; the latency bench needs them running (`make up`).

1. **Preflight.** Confirm `EMBED_MODEL` and preprocessing (the `search_query: ` prefix) match production config. If the embedding model, dimension or preprocessing changed since the last run, a new Qdrant collection (`semantic_cache_v2`, …) is required: stop and ask the user before creating it.
2. **Dataset.** Run `uv run --project proxy --group eval python eval/build_dataset.py --check`. If `eval/data/qqp_*.jsonl` are missing (they are git-ignored, so a fresh clone has none) or the check fails, run the same command without `--check`: QQP 1,000 duplicate + 1,000 non-duplicate pairs with the fixed seed, 180 near-misses and 62 paraphrases. Then rerun `--check` and record the seed and manifest. See `docs/evaluation.md` §1.
3. **Sweep.** `make eval` (thresholds 0.80–0.98 step 0.01; guard off, guard on; verifier on the best setting). Writes `sweep.csv`, `pairs.csv` and `summary.json` to `eval/report/`. `make eval` then runs `eval/make_report.py`, which draws the hit-rate vs wrong-hit-rate chart (`sweep.svg`) and writes `report.md`.
4. **Latency.** `make up`, `make dev`, then `API_KEY=<tenant key> make bench` (200 requests through the real proxy; p50/p95 for HIT-L1, HIT-L2, MISS; AT-7; writes `latency.json` and rebuilds the report). Hardware is recorded in `latency.json`.
5. **Choose** the threshold with the highest hit rate where near-miss wrong-hit rate ≤ 2% with the guard on. Decide whether the verifier is worth its latency (only enable if the numbers say so).
6. **Write up:**
   - `eval/report/report.md` is generated: rerun `eval/make_report.py` after the latency bench, never edit it by hand.
   - Fill the table in `docs/decisions/ADR-007-similarity-threshold.md`; set Status to Accepted once the user agrees.
   - README "Results" table; `progress.md` measurements; `failure-modes.md` AT-7 and AT-9 rows.
   - If the default threshold changes from the current value, propose a new Alembic migration (never edit an old one).
7. **Report** the chosen threshold, hit rate, wrong-hit rates (QQP, near-miss, share of eligible), latency table and whether the run reproduced with the same seed. Ask the user to confirm the threshold before marking ADR-007 Accepted.
