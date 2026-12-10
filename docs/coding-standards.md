# Coding standards

## 1. Design

- Pure logic separate from I/O. Clients (httpx, Redis, Qdrant, DB session) and the clock are passed in, never imported as globals inside logic.
- One orchestrator (`pipeline/orchestrator.py`) owns step order; every other module is small and testable alone.
- Functions under about 40 lines.
- Pure modules (`cache/keys.py`, `cache/mismatch.py`, `providers/breaker.py`, `pipeline/eligibility.py`) take `now` as a parameter and do no I/O.
- `cache/semantic.py` is the only importer of `qdrant_client`; its public functions require `tenant_id`.
- The router depends on the `ModelProvider` protocol (`chat`, `stream_chat`, `health_check`).
- Model names only in config. No hardcoded `qwen2.5`, `llama3.2`, `nomic-embed-text` outside `config.py`, `.env.example` and tests.

## 2. Types

- `mypy --strict` on `proxy/src/gateway`.
- Pydantic models at every boundary: HTTP, config (`pydantic-settings`), Redis JSON values, Qdrant payloads.
- Prefer `typing.Protocol` for interfaces (`ModelProvider`, breaker state store).

## 3. Errors

- One `GatewayError` hierarchy in `api/errors.py`, each subclass carrying HTTP status, OpenAI `type` and `code`; one exception handler maps them to OpenAI error JSON with `request_id`.
- No stack traces to clients.
- Broad `except` only at dependency boundaries (Redis, Qdrant, Postgres, Ollama, Presidio), always logged with `request_id`, and always mapped to a documented failure behavior.

## 4. Async and performance

- No blocking calls on the event loop: Presidio/spaCy via `asyncio.to_thread` / a thread pool.
- One shared httpx, Redis and Qdrant client each, created in lifespan.
- Every external call has a timeout (see [design.md §10](design.md#10-tunables-config-all-in-envexample)).
- Measure before optimizing; record numbers in `progress.md`.

## 5. Logging and metrics

- structlog JSON; always bind `request_id` and `tenant_id` (with `bound_contextvars`, so they unbind at the end of the request).
- Events are snake_case constants (`log.info("client_disconnected", status=499)`), never f-strings or %-args. Pass exceptions as `exc_info=exc` or use `log.exception`; only the class name is written. New field names must be added to `SAFE_FIELDS` in `gateway/logs.py` or they are dropped.
- No prompt or answer text unless `LOG_PROMPTS=true` (dev only; forced off in prod). Never log raw keys or PII.
- Metric labels: only bounded values (tenant, status, cache, layer, model, type, action, reason). Never request IDs, keys or prompts.

## 6. Lint and format

- `ruff format`; `ruff check` with rule sets `E, F, I, B, UP, ASYNC, S`.
- pre-commit: ruff, mypy, gitleaks.
- The `ruff-on-edit.sh` Claude Code hook formats and lints each edited Python file.

## 7. Tests

- Unit tests before a module is wired into the orchestrator.
- Every failure behavior has an integration test.
- Table-driven tests for guardrails and mismatch cases.
- Async tests with pytest-asyncio; HTTP mocking with respx; Redis unit tests with fakeredis, integration with testcontainers.
- 80% coverage on `cache/`, `ratelimit/`, `providers/`, `guardrails/`.

## 8. Database

- SQLAlchemy 2.0 typed ORM (`Mapped[...]`), async sessions.
- Alembic: autogenerate then hand-review; one migration per change; working downgrade; never edit an applied migration.

## 9. Secrets

- Only in git-ignored `.env`; `.env.example` lists names only. gitleaks in pre-commit and CI.

## 10. Git

- Short feature branches, squash merge.
- Conventional Commits: `feat:`, `fix:`, `test:`, `docs:`, `refactor:`, `chore:`, `ci:`.
- Tags: `v0.1.0` (MVP), `v1.0.0`, `v1.1.0`.
- `git config core.autocrlf input`; `.gitattributes` enforces LF.

## 11. Documentation

- Same change updates the matching doc: pipeline → `design.md`; endpoint → `api.md`; schema → `database.md`; failure path → `failure-modes.md`; significant decision → new ADR.
- `project-management/progress.md` and `changelog.md` updated when a task completes.
