#!/usr/bin/env bash
# SessionStart: print the current phase and next task so Claude starts with context.
# Plain stdout from SessionStart is added to Claude's context.
set -u
source "$(dirname "$0")/_lib.sh"

progress="$PROJECT_DIR/project-management/progress.md"
[ -f "$progress" ] || exit 0

phase="$(grep -E '^\| Current phase \|' "$progress" | head -1 | cut -d'|' -f3 | sed 's/^ *//;s/ *$//')"
next="$(grep -E '^\| Next task \|' "$progress" | head -1 | cut -d'|' -f3 | sed 's/^ *//;s/ *$//')"
echo "Project status (from project-management/progress.md): ${phase:-unknown}; next task ${next:-unknown}."
if [ -n "$next" ]; then
  line="$(grep -E "^- \[[ ~]\] ${next} " "$PROJECT_DIR/project-management/tasks.md" 2>/dev/null | head -1)"
  [ -n "$line" ] && echo "Next task line: $line"
fi
echo "Rules: one task at a time; tests before done; update tasks.md, progress.md, changelog.md and affected docs; ask before architecture changes (CLAUDE.md)."
exit 0
