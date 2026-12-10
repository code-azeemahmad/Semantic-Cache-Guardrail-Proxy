---
name: next-task
description: Pick up the next open task from project-management/tasks.md and drive it to done (implement, test, update tracking and docs). Use when the user says "next task", "continue", or names a task ID like T2.6.
argument-hint: "[task-id]"
disable-model-invocation: true
---

# Next task

Work on exactly one task. Task ID requested: `$ARGUMENTS` (empty means the first open `[ ]` task in phase order).

1. **Orient.** Read `project-management/progress.md` (status) and find the task line in `project-management/tasks.md`. If an earlier task in the same phase is still open, say so and ask before skipping ahead. Never start Redis caching, Qdrant, Grafana or the dashboard before Phase 1 is done.
2. **Read the specs** for this task using the table in `CLAUDE.md` (always `docs/implementation-plan.md` for the phase's exit criteria; plus `design.md`, `api.md`, `database.md`, `security.md` as relevant). Check `docs/decisions/` for ADRs that constrain it, and the open decisions list for anything unresolved that this task depends on. If it depends on an open decision, use the working assumption and say so.
3. **Mark in progress:** change `[ ]` to `[~]` in `tasks.md`.
4. **Tests first** for pure logic (`tests/unit/...`), then the implementation, then integration tests for any I/O or failure path. Follow `docs/coding-standards.md` (pure logic without I/O, time injected, functions under ~40 lines, `mypy --strict`, OpenAI error shape).
5. **Verify:** `uv run --project proxy ruff check .`, `uv run --project proxy mypy --strict proxy/src/gateway`, `uv run --project proxy pytest proxy/tests/unit -q`, plus integration tests the task touches. If a phase exit task, run the exact exit check from `implementation-plan.md` and record numbers.
6. **Review:** if the change touches `auth/`, `cache/`, `guardrails/`, `db/` or logging, run the `tenant-isolation-reviewer` and `pii-privacy-auditor` subagents. For `providers/` or streaming, run `reliability-reviewer`. Fix findings.
7. **Update tracking and docs in the same change:**
   - `tasks.md`: `[~]` → `[x]`.
   - `progress.md`: Status table (next task), phase tracker, measurements, a dated log line.
   - `changelog.md` `[Unreleased]` for user-visible changes.
   - Pipeline → `design.md`; endpoints → `api.md`; schema → `database.md`; failure path → `failure-modes.md`.
8. **Report** in a few lines: what changed, test results, numbers measured, and the next task. Suggest a Conventional Commit message; do not push.

Stop and ask the user before any architecture change (new process/service/store, cache key, embedding model, breaker semantics, anything contradicting an ADR).
