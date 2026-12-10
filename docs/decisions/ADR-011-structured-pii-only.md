# ADR-011: Treat only structured PII as PII

- **Status:** Accepted (owner's choice, 2026-12-10); entities now come from the mismatch guard, not the PII scan ([ADR-012](ADR-012-tokenizer-only-pii-scan.md))
- **Date:** 2026-12-10
- **Phase:** 3

> Amended by ADR-012: the PII scan no longer returns spaCy entities (`PiiScan.entities` is gone); the mismatch guard runs its own NER on L2 candidates and must still compare PERSON and LOCATION.

## Context

T3.2 listed PERSON and LOCATION among the PII entities, detected by spaCy NER (`en_core_web_md`). The T3.6 table (30 PII and 30 clean prompts, `test_guard_table.py`) showed that 8 of the 30 clean prompts were redacted: "What is the capital of <LOCATION>?", "Who was <PERSON>?", even "Convert 30 Celsius to <PERSON>" (Fahrenheit). With the default `pii_mode=redact`, the model then answers a mangled question, and under ADR-005 every such request is never cached. That makes ordinary general-knowledge traffic uncacheable, which undermines the project's main metric, the hit rate. The same table showed phone recall of 5/9 at the 0.5 threshold, below the ≥ 90% exit bar, because Presidio scores a phone number without a nearby context word 0.4.

## Decision

- PII means structured identifiers only: EMAIL_ADDRESS, PHONE_NUMBER, CREDIT_CARD, IBAN_CODE, IP_ADDRESS, US_SSN. PERSON and LOCATION are no longer redacted, flagged or blocked as PII.
- spaCy still extracts names, places and dates on every scan (`PiiScan.entities`) for the mismatch guard (Phase 5).
- PHONE_NUMBER is accepted at score ≥ 0.4; every other entity keeps 0.5.

## Consequences

- On the table: PII recall 30/30 (emails, phones, cards 9/9 each) and 0/30 clean prompts redacted.
- This narrows what ADR-005 ("never cache PII") and requirement N6 mean by PII: structured identifiers. A prompt that carries only a personal name, a street address (Presidio never detected those) or a home town reaches the model, can be cached, and can be served to other users of the same tenant. This is a documented limit (security.md). ADR-005 still blocks caching for every structured-PII request, and AT-4 must use structured values only.
- Recall for the redacted entities no longer depends on the spaCy model size, so `en_core_web_lg` would only matter for the mismatch guard's entities.
- The phone threshold flags some numeric strings: 2 of 17 in a probe (an invoice id `2024-0042-17` and GPS coordinates). They are redacted to `<PHONE_NUMBER>` and become uncacheable; a numeric stop string can likewise get 403 `pii` in redact/block mode. Both fail safe.
- Cached entries (L1 answer, Qdrant `prompt_norm`/`answer`) may now hold real names, still scoped to their tenant. The mismatch guard (Phase 5) must compare PERSON and LOCATION from `PiiScan.entities`, so "Who is John Smith?" never gets the cached answer about Jane Smith.
- Revisit if a tenant needs name redaction: a per-tenant option (`pii_entities`) would be the next step, not a global change back.

## Alternatives considered

- Keep PERSON and LOCATION: most private, but about 27% of ordinary prompts are mangled and never cached.
- Keep PERSON, drop LOCATION: still breaks every question about a well-known person.
- Lower every threshold to 0.4: simpler, but admits weaker matches for all entities, unmeasured.
- Keep 0.5 and add phone context words: fewer false positives, but bare numbers are still missed, likely below the 90% bar.
