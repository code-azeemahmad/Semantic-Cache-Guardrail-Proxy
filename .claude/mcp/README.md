# MCP notes

**No shared MCP servers are configured, so there is no root `.mcp.json`.** The plan does not need one: Claude Code reaches everything through the shell (`uv`, `docker compose`, `curl`, `git`), and the stores hold tenant data that should not be exposed to a tool server by default.

Optional, personal (configure in your user scope with `claude mcp add`, never commit credentials):

| Server type | When it might help | Rules if you add it |
| --- | --- | --- |
| Postgres (read-only) | Inspecting the `requests` log while tuning | Read-only role, dev database only, never production |
| GitHub | Reviewing CI runs and PRs | Your own token in user scope |
| Browser automation | Checking the V1.1 dashboard (Phase 11) | Local URLs only |

If a server ever becomes necessary for everyone, add it to a root `.mcp.json` with environment-variable references (no literal secrets) and record why in an ADR.
