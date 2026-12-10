#!/usr/bin/env bash
# PreToolUse (Bash): block shell commands that expose secrets or destroy data.
# Exit 2 blocks the call and shows stderr to Claude.
set -u
source "$(dirname "$0")/_lib.sh"

cmd="$(json_field tool_input.command)"
[ -z "$cmd" ] && exit 0

block() { echo "Blocked by .claude/hooks/guard-secrets.sh: $1" >&2; exit 2; }

# Reading or printing real env files (.env.example is fine)
env_token='(^|[[:space:]/=<"'"'"'])\.env(\.(local|dev|prod|production))?([[:space:]"'"'"';|&)<>]|$)'
reader='(^|[[:space:];&|(])(cat|less|more|head|tail|bat|grep|rg|awk|sed|source|xxd|strings|base64|cp|scp|curl)([[:space:]]|$)|(^|[[:space:];&|])\.[[:space:]]'
if printf '%s' "$cmd" | grep -Eq "$env_token" && printf '%s' "$cmd" | grep -Eq "$reader"; then
  block "do not read, copy or print .env files; use .env.example for variable names (docs/dev-environment.md §7)."
fi
if printf '%s' "$cmd" | grep -Eq '(^|[;&|][[:space:]]*)(env|printenv|export[[:space:]]+-p|set)([[:space:]]*$|[[:space:]]*[|;&>])'; then
  block "do not dump the environment; it may contain ADMIN_TOKEN, API_KEY_PEPPER or TUNNEL_TOKEN."
fi
if printf '%s' "$cmd" | grep -Eq 'git[[:space:]]+add[^|;&]*(^|[[:space:]/])\.env([[:space:]]|$)'; then
  block "never stage .env; secrets live only in the git-ignored .env."
fi

# Destructive operations
if printf '%s' "$cmd" | grep -Eq 'docker[[:space:]]+compose[^|;&]*[[:space:]]down[^|;&]*(-v|--volumes)'; then
  block "'docker compose down -v' deletes Postgres/Qdrant volumes (tenants, keys, policies). Ask the user first."
fi
if printf '%s' "$cmd" | grep -Eq 'docker[[:space:]]+(volume[[:space:]]+(rm|prune)|system[[:space:]]+prune)'; then
  block "deleting Docker volumes/system prune can destroy tenant data. Ask the user first."
fi
if printf '%s' "$cmd" | grep -Eq 'git[[:space:]]+push[^|;&]*(--force|[[:space:]]-f([[:space:]]|$))'; then
  block "force push is not allowed; use a new commit."
fi
if printf '%s' "$cmd" | grep -Eq 'alembic[^|;&]*downgrade[[:space:]]+base'; then
  block "'alembic downgrade base' drops every table. Ask the user first."
fi
exit 0
