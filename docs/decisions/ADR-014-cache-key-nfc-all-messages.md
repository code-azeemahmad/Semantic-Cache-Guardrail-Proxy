# ADR-014: Cache keys use NFC and hash every message with its role

- **Status:** Accepted (owner's choice, 2026-12-10)
- **Date:** 2026-12-10
- **Phase:** 4
- **Amends:** [design.md §4](../design.md#4-cache-keys) (normalization; what the digest covers)

## Context

design.md §4 specified the L1 key as SHA-256 over the model, the system hash, the user message normalized with Unicode **NFKC**, and the sampling parameters. NFKC is a compatibility normalization: it maps superscripts, subscripts and fraction characters to plain digits. "what is 3²?" and "what is 32?" normalize to the same text, so one would be served the other's cached answer. The same holds for "x₂"/"x2" and "½"/"1⁄2". An exact-cache wrong hit is the failure this project measures itself against.

The spec also named only "the user message", while warning never to hash only the last user message.

## Decision

- Text in cache keys is normalized with **NFC** (canonical composition: an accented letter typed as one or two code points is the same), then trimmed with whitespace runs collapsed to one space. Case is kept. Compatibility forms (fullwidth letters, ligatures, superscripts) stay distinct.
- The digest is SHA-256 over canonical JSON (sorted keys, no spaces, ASCII escapes) of the resolved model, **every message as `[role, normalized content]` in order**, and the parameters `temperature`, `top_p`, `max_tokens`, `response_format`, `seed`, `stop` (a single stop string counts as a one-element list). `stream`, `stream_options` and the cache mode are not part of it.
- `system_hash` (normalized system messages, or "" without one) and `params_hash` are computed separately for the L2 filters. The system prompt is already inside the digest through the message list.
- Key format unchanged: `exact:{tenant}:{ns}:{sha256}`; L2 point ID = UUIDv5 of that key under a fixed namespace.
- `cache/keys.py` pins the canonical layout and the namespace with tests: changing either empties L1 and re-keys L2.

## Consequences

- A fullwidth or ligature variant of a cached prompt misses instead of hitting. This is cosmetic and rare in API traffic.
- Message order and roles are part of the key, so a system prompt moved after the user message, or text split across two messages, misses. Eligibility (single turn, ADR-004) already limits which shapes reach the cache.
- Fields outside the six parameters do not reach the key; eligibility (T4.2) must make a request with any answer-changing extra field ineligible.
