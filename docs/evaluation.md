# Evaluation

The semantic cache is only worth having if it is measured. This document defines the dataset, sweep, latency benchmark and report. Phase 8 produces `eval/report/report.md` and the final [ADR-007](decisions/ADR-007-similarity-threshold.md).

## 1. Dataset (`eval/build_dataset.py`)

| Set | Size | Source | Role |
| --- | --- | --- | --- |
| Duplicates | 1,000 pairs | QQP, fixed seed | Sanity check (QQP means same intent, not same answer) |
| Non-duplicates | 1,000 pairs | QQP, fixed seed | Sanity check |
| Near-misses | ~150 pairs (180 built) | Hand-written: numbers, negations, entities, comparatives, dates | **Decisive test** |
| Domain paraphrases | ~50 pairs | Hand-written | Realistic hits |

Built by `uv run --project proxy --group eval python eval/build_dataset.py` (T8.1). Every file under `eval/data/` uses one schema: `{"a", "b", "label": "same" | "different", "category", "source"}`.

| File | Rows | Committed | Contents |
| --- | --- | --- | --- |
| `qqp_duplicates.jsonl` | 1,000 | No | QQP pairs with label 1, `source` `qqp:train:<idx>` |
| `qqp_non_duplicates.jsonl` | 1,000 | No | QQP pairs with label 0 |
| `near_misses.jsonl` | 180 | Yes | 46 seeded in T5.3 from the mismatch unit table, 104 hand-written in T8.1, and 30 held out in T8.2. Categories: numbers 33, negation 43, entities 27, comparison 26, time 22, arithmetic 15, direction 14 |
| `paraphrases.jsonl` | 62 | Yes | 20 from T5.3, 30 from T8.1 and 12 held out in T8.2, covering support, billing, shipping, how-to and facts |
| `manifest.json` | | Yes | Seed, QQP source and revision, and per file the row count, category counts and sha256. It has no timestamps, so a rebuild is byte-identical |

- **QQP source.** `nyu-mll/glue`, config `qqp`, split `train`, revision `bcdcba79d07bc864c1c254ccfcedcce55bcc9a8c`. The builder fetches only `qqp/train-00000-of-00001.parquet` (`hf_hub_download`, cached under `~/.cache/huggingface`).
- **QQP sampling.**
  - Cleaning: whitespace is normalized with `normalize_text` from `cache/keys.py`. Rows are dropped when a question is empty, the two questions are identical, or either question is longer than 500 characters. This keeps 363,782 of 363,846 rows.
  - Sampling: rows are sorted by `idx`, then `random.Random(20261212).sample` takes 1,000 per label. The sample depends only on the data revision and the seed.
- **QQP licence.** QQP is released under Quora's terms, so the sampled pairs are git-ignored and rebuilt from the seed.
- **`--check`.** Rebuilds everything in memory and exits 1 if any file differs from `manifest.json`. This is the "reproducible with seed" proof for the Phase 8 exit.
- **Validation.** The builder refuses hand-written rows that have:
  - a missing field, a wrong label or an unknown category;
  - empty text, or identical `a` and `b`;
  - a pair repeated in either order, within a file or across files;
  - text that looks like an email address or phone number.

  After any edit, rebuild so the manifest matches. A unit test fails if it doesn't.
- **Adding a case.** Add single cases with the `/mismatch-case` skill. The T8.1 rows are deliberately **not** in the mismatch unit table: some are hard cases the guard may miss, such as lower-case entities, "a dozen" vs 10, last week vs next week, and increase vs decrease. The sweep measures them and the report lists the misses.
- **Held-out rows (`source` `T8.2 held-out`).** These rows were committed (69b8858) before the guard learned prefix negation and antonyms, and the guard was not tuned to them afterwards. They check that the T8.2 guard change generalizes beyond the T8.1 leaks that motivated it. `pairs.csv` carries `source`, so the report can split results by origin.
- **Phase 5 exit test.** `test_phase5_exit.py` uses only the T5.3 rows, so growing these files does not move that past gate.

## 2. Threshold sweep (`eval/sweep.py`)

- Thresholds 0.80 to 0.98 in 0.01 steps.
- Configurations: mismatch guard off; mismatch guard on; best setting with verifier on (`verify_band > 0`).
- Embeddings with the exact production preprocessing (`search_query: ` prefix, same normalization, `EMBED_MODEL`).
- Metrics per threshold:
  - hit rate = accepted duplicates / duplicates
  - wrong-hit rate = accepted non-duplicates / non-duplicates (reported separately for QQP and near-miss sets)
  - wrong hits as a share of all eligible requests
- Output: CSV in `eval/report/` (T8.2). The hit-rate vs wrong-hit-rate chart (matplotlib) is drawn from it for the report (T8.3).
- Reproducible: same seed → same numbers. **Verified at the Phase 8 exit (T8.6, 2026-12-13)** from scratch: the QQP sample deleted and rebuilt from the pinned revision (byte-identical, `--check` OK), then `sweep.py --no-cache` (every embedding and verdict recomputed, 9 min). All pair scores identical (max difference 0.0) and all 38 rows without the verifier identical, including 0.88 and 0.90. Only verifier verdicts vary: 6 of 594 changed (5 involve a 1.5 s timeout under CPU load, 1 flipped same → different), moving 4 band-0.10 rows by one pair. The verifier is off by default (ADR-007), so the adopted numbers do not depend on it.

**Implementation (T8.2): `make eval`, or `uv run --project proxy --group eval python eval/sweep.py`.**
- **Requests.** Each labelled pair is one eligible request against one stored candidate: `a` is the cached prompt, `b` the query. The 2,242 pairs are the denominator of "wrong hits as a share of eligible requests".
- **Same decision as production (`pipeline/l2.py`), without Qdrant:**
  - text: `normalize_text`;
  - vector: the gateway's `OllamaEmbedder` (prefix and dimension check);
  - score: cosine similarity, accepted at score ≥ threshold (Qdrant's `score_threshold`);
  - guard: `check_mismatch(b, a, …)` with the NER-only `SPACY_MODEL`;
  - verifier: the gateway's `Verifier` (1.5 s deadline), asked only when `should_verify`, after the guard. Anything but YES is a miss.
- **Hit rate** is reported separately for QQP duplicates (the choice criterion) and for domain paraphrases.
- **Verifier configurations.** Guard on, thresholds from chosen − 0.05 up to chosen, bands 0.02 / 0.05 / 0.10.
- **Outputs in `eval/report/`** (committed; ids, scores, guard reasons and verdicts, no text):
  - `sweep.csv`: one row per configuration;
  - `pairs.csv`: one row per pair;
  - `summary.json`: setup (models, Ollama version, CPU, memory, seed, manifest hash), chosen row, verifier latency, embedding drift.
- **Cache.** Vectors and verdicts (with each call's latency) are cached in git-ignored `eval/data/cache/`, keyed by model and text, so a rerun is byte-identical in about 30 s. `--no-cache` recomputes everything (about 5 min of embeddings and 3 min of verifier on the dev machine). Each run re-embeds 20 cached texts and records the largest drift.

## 3. Choosing the threshold

Pick the threshold with the highest hit rate whose near-miss wrong-hit rate is ≤ 2% with the guard on. Record the choice, hit rate at that point, and whether the verifier earned its latency in ADR-007, then update the `similarity_threshold` default via a migration if it changes from 0.90.

## 4. Latency benchmark (`eval/latency_bench.py`)

200 requests through the real proxy against real Ollama; p50 and p95 for HIT-L1, HIT-L2, MISS. List hardware. Answers: is an L2 hit actually worth its embedding cost on this machine (AT-7: L2 hit p95 ≥ 10x faster than miss p95)?

- **Run.** `make up`, `make dev`, then `API_KEY=<tenant key> make bench` (key from `scripts/create_key.py`, taken from the environment and never printed). It runs `eval/latency_bench.py` and then `eval/make_report.py`, which fills the report's latency section from `eval/report/latency.json`; make stops before the report when the bench exits non-zero (`latency.json` is still written). Any non-zero exit is a failed run: AT-7 failed or undecided (no HIT-L2 or no MISS), any request error, any `MISS-FALLBACK`, the warm-up aborted, or the gateway unreachable. Environment: `API_KEY` (required), `BASE_URL` (default `http://127.0.0.1:8000`), `OLLAMA_URL` (default `http://127.0.0.1:11434`, for the preload and its version). Flags: `--requests` (200), `--threshold` (recorded only, default 0.90), `--embed-model` (preloaded, default `EMBED_MODEL` or `nomic-embed-text`), `--out`.
- **Traffic.** The hand-written paraphrase pairs: per pair `a` (miss, answer stored), `b` (L2 hit if it scores above the tenant's threshold and passes the guard, else a miss), `a` again (L1 hit); then `a` repeats until 200. 62 pairs give 186 + 14 repeats. Non-streaming, `temperature` 0, `max_tokens` 96, one request at a time (latency without queueing), requests at least 1.05 s apart to stay inside the default 60/min policy; a 429/503 waits `Retry-After` (capped at 60 s) and is retried, counted as a shed and not timed; after 20 sheds in a run any further one is an error. A read timeout (130 s per request; 5 s to connect, since under WSL a closed local port times out instead of refusing) is an error and the run goes on. Before the run it loads the primary (from `/v1/models`) and `EMBED_MODEL` directly in Ollama: a cold load through the gateway outlasts its timeouts and every answer then comes from the fallback (FM-16; the first T8.4 run measured exactly that, 200/200 fallback misses). One uncounted warm-up request follows; if it errors or comes from the fallback, the run aborts at once (restart the gateway to close the breaker, then rerun).
- **Recorded.** Client-side wall time per request, grouped by the `X-Cache` header (never by what the plan expected). A miss answered by any model but the primary (`X-Model-Used`) is recorded as `MISS-FALLBACK`, not `MISS`: fallback answers are never cached, so they would otherwise hide a down primary; any `MISS-FALLBACK` also makes the run exit 1. Each run puts a fresh tag in the system prompt; the system prompt is part of the L1 key and the L2 scope, so a run never hits answers from an earlier run and needs no admin flush.
- **Output.** `latency.json`: `by_status` (`n`, `p50_ms`, `p95_ms`), `at7` (`ratio`, `passed`), counts of requests, sheds and errors, the setup (CPU, memory, platform, Ollama version, primary model, tenant threshold given with `--threshold`, default 0.90) and the note the report prints. No prompt, answer or key. `--out` writes elsewhere, for comparison runs the report does not read.

## 5. Report (`eval/report/report.md`)

Generated by `eval/make_report.py` (T8.3; `make eval` runs it after the sweep) from `sweep.csv`, `pairs.csv`, `summary.json`, the manifest and `latency.json` (T8.4). Output: `report.md` and `sweep.svg`, both deterministic. The SVG has no date and a fixed hash salt; SVG rather than PNG because `eval/report/*.png` is git-ignored and SVG diffs as text. Only hand-written pairs are quoted; QQP rows appear as counts and ids (Quora's terms). Sections: setup (models, versions, hardware, seed), dataset summary, sweep chart, table around the chosen threshold, guard on/off comparison, verifier result, latency table, chosen threshold and justification, known failure examples, how to reproduce. The README Results table is filled from it.

## 6. Re-run triggers

Any change to the embedding model, dimension, preprocessing or mismatch guard; monthly dependency updates; a new Qdrant collection.

## 7. Bonus (after MVP)

Benchmark `phi4-mini` against `qwen2.5:3b` and `llama3.2:3b` on your own prompts and add it to the report.
