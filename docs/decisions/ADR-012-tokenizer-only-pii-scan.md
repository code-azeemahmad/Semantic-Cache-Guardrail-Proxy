# ADR-012: Scan for PII without spaCy's neural components; NER moves to the mismatch guard

- **Status:** Accepted (owner's choice, 2026-12-10)
- **Date:** 2026-12-10
- **Phase:** 3

## Context

T3.2 ran the full `en_core_web_md` pipeline (tok2vec, tagger, parser, attribute ruler, lemmatizer, NER) on every message. That one pass gave both the PII findings and the named entities the Phase 5 mismatch guard would reuse. Since ADR-011, every PII entity is pattern or checksum based (email, phone, card, IBAN, IP, SSN), so the neural components no longer help find PII. T3.8 (`eval/guard_bench.py`) measured that those components were about 90% of the scan's cost: about 22 ms per 1,000 characters. An 11k-character prompt, which the length guard still admits, took ~255 ms on an idle machine. The largest admitted requests (~11.5k message characters plus ~16k of `stop`/`response_format`) took ~600 ms, so with the 300 ms budget they always failed closed with 503 `guardrail_unavailable` for strict tenants. Eight concurrent short requests reached p95 144 ms, above the 80 ms Phase 3 target.

## Decision

- The PII detector disables every spaCy pipeline component after loading `SPACY_MODEL` and adds one trivial component, `lowercase_lemma`, which sets each token's lemma to its lowercase text. Presidio matches its context words ("phone", "ssn", "ip") against lemmas, so without it context enhancement would silently switch off.
- `PiiScan` and `GuardOutcome` no longer carry named entities. The Phase 5 mismatch guard runs NER itself, only when an L2 candidate exists, so the guard path never pays for it. `cache/mismatch.py` stays pure and receives the entities.
- `pii_mode=off` skips the PII scan entirely: there is nothing to decide, so it takes no queue slot.

## Consequences

- Measured with the real detector on the dev machine (i7-1355U, WSL), before → after:
  - Serial, the 60 table prompts × 10: p95 29.9 → **3.9 ms** (2.8 ms without the lemma component).
  - One 11k-character prompt: ~255 → ~19 ms.
  - 8 requests at once: p95 144 → 23 ms.
  - No largest-admitted request fails closed any more.
- PII recall is unchanged: 30/30 on the T3.6 table, 0/30 clean prompts redacted. Context words still raise scores ("my phone number is …" 0.75, "server ip …" 0.95; pinned by `test_pii.py`); they match the lowercase word form, not a true lemma ("phones" no longer matches "phone").
- `SPACY_MODEL` is still loaded at startup and still required. Its vectors and weights stay in memory, unused for now. Phase 5 decides whether the mismatch guard reuses this model, with the components it needs, or loads its own.
- A test pins the pipeline to that one component (`test_pii.py`), and the table test fails if guard p95 goes over 80 ms.

## Alternatives considered

- Keep the full pipeline and raise `GUARD_TIMEOUT_MS` or lower `max_prompt_tokens`: entities stay free for Phase 5, but long prompts are slow or rejected and bursts miss the target.
- Run NER only on the last user message, truncated to about 2k characters: a middle ground with more code, and Phase 5 needs the candidate's entities computed anyway.
