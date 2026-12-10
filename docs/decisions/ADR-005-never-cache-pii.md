# ADR-005: Never cache PII requests

- **Status:** Accepted
- **Date:** 2026-12-10
- **Phase:** 3–4

## Context

Even when the prompt is redacted before the model sees it, the answer can echo or infer personal data, and caches persist content for hours across requests. The privacy target is that raw PII is never written to Redis, Qdrant, Postgres or logs.

## Decision

Any request where input PII was found (in any `pii_mode` except `off`) is ineligible for L1 and L2. Answers with output PII are also not cached.

## Consequences

- Removes a whole class of leakage at the cost of hit rate on PII-bearing traffic.
- PII detection is automated and English-only; misses are possible, so prompt logging stays off in production and a leak test runs in CI.

## Alternatives considered

- Cache redacted prompt/answer pairs: answers may still contain PII or tenant-specific facts. Revisit only with strong output redaction and evidence from tests.
