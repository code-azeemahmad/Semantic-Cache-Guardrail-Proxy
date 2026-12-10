#!/usr/bin/env bash
# PostToolUse (Edit|Write): format and lint the edited Python file with ruff.
# Remaining lint errors are reported to Claude with exit 2 (the edit already happened).
set -u
source "$(dirname "$0")/_lib.sh"

file="$(json_field tool_input.file_path)"
case "$file" in *.py) ;; *) exit 0 ;; esac
[ -f "$file" ] || exit 0
[ -f "$PROJECT_DIR/proxy/pyproject.toml" ] || exit 0   # before Phase 0 there is nothing to run
command -v uv >/dev/null 2>&1 || { echo "ruff-on-edit: uv not found; skipping" >&2; exit 0; }

cd "$PROJECT_DIR" || exit 0
uv run --quiet --project proxy ruff format "$file" >/dev/null 2>&1
out="$(uv run --quiet --project proxy ruff check --fix "$file" 2>&1)"
if [ $? -ne 0 ]; then
  echo "ruff found problems in $(rel_path "$file") (rules E,F,I,B,UP,ASYNC,S; see docs/coding-standards.md):" >&2
  printf '%s\n' "$out" | tail -n 40 >&2
  exit 2
fi
exit 0
