---
name: mismatch-case
description: Add a semantic-cache near-miss or paraphrase case (e.g. "refund window 30 days" vs "60 days") to the mismatch-guard unit tests and the eval dataset, then check the guard handles it. Use when a wrong cache hit is reported or a new near-miss category is found.
argument-hint: "\"query A\" \"query B\" [same|different]"
---

# Add a mismatch-guard case

Arguments: query A = `$0`, query B = `$1`, expected = `$2` (`different` if omitted: should be a MISS).

Background: `docs/design.md` §5. The guard (`proxy/src/gateway/cache/mismatch.py`, pure, no I/O) rejects a candidate when the normalized query and cached prompt differ in numbers (incl. number words), arithmetic operators, negations (not, no, never, without, except, n't, and a negating prefix such as un-/in-/dis- on a word the other side has), antonyms from a small table (allow/forbid, open/closed, early/late ...), comparison words (more, less, before, after, above, below), direction, time words, or named entities. When extraction is uncertain it must treat the pair as a miss.

1. **Privacy check.** If either query contains real personal data, replace it with obviously fake values first. Never commit real PII.
2. **Classify** the pair: numbers, arithmetic, negation, antonym, comparison, direction, time, entities, or paraphrase (same). In the eval files antonym pairs go under the closest existing category (negation, comparison, time or direction).
3. **Unit test.** Add a row to the table-driven test in `proxy/tests/unit/cache/test_mismatch.py` (keep the case count visible; Phase 5 needs ≥ 40). Use the same normalization as `cache/keys.py`.
4. **Eval data.** Append the pair to `eval/data/near_misses.jsonl` (label `different`) or `eval/data/paraphrases.jsonl` (label `same`) with fields `{"a", "b", "label", "category", "source"}`. Use `source` `mismatch-case:<YYYY-MM-DD>`, never `T5.3 unit table`: the Phase 5 exit test counts only that value. Then rebuild with `uv run --project proxy --group eval python eval/build_dataset.py`. It validates the row and refreshes `eval/data/manifest.json`, and a unit test fails if the manifest is stale.
5. **Run** `uv run --project proxy pytest proxy/tests/unit/cache/test_mismatch.py -q`.
6. **If it fails,** fix `mismatch.py` conservatively (prefer a miss over a wrong hit) and rerun all mismatch tests so earlier cases still pass. Do not lower the bar by deleting cases.
7. **If the guard cannot catch it** without hurting paraphrase hits, say so and recommend running `/eval-sweep` to see whether a threshold change or the verifier is needed.
8. Log the addition in `project-management/progress.md`.
