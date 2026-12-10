# Changelog

All notable user-visible changes. Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/). Planned tags: v0.1.0 (MVP), v1.0.0 (V1), v1.1.0 (admin UI).

## [Unreleased]

### Added
- Client disconnects (while waiting for the first token, mid-stream, or during a non-streaming request) now cancel the upstream model call within a second.
- `POST /v1/chat/completions` passthrough to Ollama, streaming (SSE with keep-alive comments) and non-streaming, OpenAI response shape with consistent `id`/`model` and `X-Model-Used`; upstream failures mapped to 502/503/504 OpenAI-style errors.
- Project documentation set: CLAUDE.md, README, PRD, requirements, architecture, design, API, data design, security, tech stack, testing, evaluation, roadmap, implementation plan, coding standards, folder structure, dev environment, deployment, failure modes, runbook, ADR-001 to ADR-008, task list and progress tracker.
- `X-Request-Id` on every response and in error bodies; JSON logs with the request ID.
- `GET /v1/models` listing `default` and the primary model (OpenAI list shape).
- Minimal gateway app with `GET /healthz`, environment-based settings, Makefile targets, pre-commit hooks (ruff, mypy, gitleaks), a GitHub Actions CI workflow (lint, typecheck, unit tests) and the dev stores in `deploy/compose.yaml`.
- Claude Code configuration: settings with permissions and hooks, project skills and subagents.
