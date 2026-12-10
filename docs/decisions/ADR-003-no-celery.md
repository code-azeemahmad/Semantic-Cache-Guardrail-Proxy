# ADR-003: No Celery; in-process batch writer plus scheduler container

- **Status:** Accepted
- **Date:** 2026-12-10
- **Phase:** 7

## Context

Background work is small: writing request-log rows, deleting expired Qdrant points every 15 minutes, pruning rows older than 30 days. Celery would add a broker and a worker for millisecond jobs.

## Decision

- Request logs: an in-process asyncio queue (max 10,000) drained in batches of up to 100 rows or every 2 s, flushed on shutdown, dropping oldest when full.
- Periodic jobs: a scheduler container running the same image (`python -m gateway.scheduler.run`).

## Consequences

- Fewer services; nothing in the request path waits on Postgres.
- Log rows can be lost on a crash or prolonged Postgres outage (accepted; logs are observability, not billing).
- Revisit if jobs become long-running or need retries across restarts.

## Alternatives considered

- Celery + Redis broker: extra operational weight. Arq/RQ: still a worker and queue for trivial jobs.
