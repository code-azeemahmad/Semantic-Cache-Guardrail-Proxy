# ADR-001: One uvicorn worker

- **Status:** Accepted
- **Amended 2026-12-11 (T6.3):** `MAX_INFLIGHT` is 1, not 2 (equal to `OLLAMA_NUM_PARALLEL=1` on the CPU-only dev machine); inference runs on CPU, not the 8 GB GPU. The decision (one worker process) is unchanged.
- **Date:** 2026-12-10
- **Phase:** 0

## Context

All inference runs on one 8 GB GPU through one Ollama server. The proxy enforces a global concurrency limit (`MAX_INFLIGHT=2`, bounded queue 16) and per-model circuit breakers. With several worker processes each would hold its own semaphore and breaker, multiplying the real concurrency and splitting failure counts.

## Decision

Run the proxy as a single uvicorn process (`--workers 1`). Keep breaker state behind a replaceable interface so Redis-shared state can be added if more processes are ever needed.

## Consequences

- Semaphore and breakers are global without coordination; simple and testable.
- CPU-bound work (Presidio/spaCy) must run in a thread pool so the event loop never blocks.
- Throughput ceiling is the GPU, not the proxy, so one process is enough. Revisit only with multiple Ollama nodes or measured proxy CPU saturation (then: Redis-shared breaker state, Future).

## Alternatives considered

- Multiple workers with Redis-coordinated semaphore and breaker: more moving parts for no throughput gain on one GPU.
