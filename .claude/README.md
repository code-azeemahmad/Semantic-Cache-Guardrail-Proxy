# .claude/

Claude Code project configuration. Rules and the doc index live in the root `CLAUDE.md`.

| Path | What |
| --- | --- |
| `settings.json` | Shared permissions (allow / ask / deny) and hook registration |
| `hooks/session-context.sh` | SessionStart: prints current phase and next task |
| `hooks/guard-secrets.sh` | PreToolUse Bash: blocks reading `.env`, dumping env, `compose down -v`, volume prune, force push, `alembic downgrade base` |
| `hooks/migration-guard.sh` | PreToolUse Edit/Write: denies edits to committed Alembic migrations |
| `hooks/ruff-on-edit.sh` | PostToolUse Edit/Write: ruff format + check on edited `.py` |
| `hooks/arch-guard.sh` | PostToolUse Edit/Write: `qdrant_client` only in `cache/semantic.py`, no hardcoded model names, pure modules stay pure, no `print()` |
| `hooks/stop-unit-tests.sh` | Stop: runs unit tests once per changed tree; blocks finishing if they fail |
| `skills/next-task` | `/next-task [id]`: one task end to end with tracking updates |
| `skills/mismatch-case` | `/mismatch-case "A" "B" [same/different]`: add a near-miss case |
| `skills/eval-sweep` | `/eval-sweep`: threshold sweep, latency bench, report, ADR-007 |
| `skills/failure-drill` | `/failure-drill AT-n`: run and record an acceptance test |
| `skills/new-adr` | `/new-adr "title"`: new ADR from template |
| `agents/tenant-isolation-reviewer.md` | Cross-tenant leakage review |
| `agents/pii-privacy-auditor.md` | PII / prompt persistence review |
| `agents/reliability-reviewer.md` | Breaker, streaming, limiter, failure paths |
| `agents/docs-sync-checker.md` | Docs ↔ code ↔ tracking consistency |
| `mcp/README.md` | Why there is no `.mcp.json`, optional personal servers |

Hooks are bash scripts and need `python3` and (from Phase 0) `uv`; run Claude Code inside WSL2. Hooks that need `proxy/` exit quietly until Phase 0 creates it. Personal overrides go in `.claude/settings.local.json` (git-ignored). No plugin package is included: skills, agents and hooks here are project-specific, so a plugin would add packaging without reuse.
