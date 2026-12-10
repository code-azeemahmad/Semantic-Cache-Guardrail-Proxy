#!/usr/bin/env bash
# PreToolUse (Edit|Write): never edit an Alembic migration that is already committed.
# New migration files are allowed. Rule source: docs/database.md "Migrations".
set -u
source "$(dirname "$0")/_lib.sh"

file="$(json_field tool_input.file_path)"
[ -z "$file" ] && exit 0
rel="$(rel_path "$file")"

case "$rel" in
  proxy/migrations/versions/*.py) ;;
  *) exit 0 ;;
esac

if git -C "$PROJECT_DIR" cat-file -e "HEAD:$rel" 2>/dev/null; then
  cat <<JSON
{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"$rel is a committed Alembic migration. Never edit an applied migration: create a new one with 'cd proxy && uv run alembic revision --autogenerate -m ...', hand-review it, and give it a working downgrade."}}
JSON
fi
exit 0
