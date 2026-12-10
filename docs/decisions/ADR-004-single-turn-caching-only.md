# ADR-004: Cache single-turn requests only

- **Status:** Accepted
- **Date:** 2026-12-10
- **Phase:** 4

## Context

A multi-turn answer depends on the whole conversation. Hashing only the last user message would return answers computed for a different context; hashing the whole history makes hits rare and semantic matching of histories unreliable.

## Decision

Only requests with one user message plus an optional system message are cache-eligible. The system prompt is part of the key (`system_hash`). Tool calls are never cached.

## Consequences

- Clear, testable eligibility; no context-mismatch hits.
- Chat-style apps with history get `X-Cache: INELIGIBLE`. Multi-turn caching is Future work.

## Alternatives considered

- Hash the full history: low hit rate, complex normalization. Last-message-only: incorrect answers.
