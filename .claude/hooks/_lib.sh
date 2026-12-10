#!/usr/bin/env bash
# Shared helpers for project hooks. Sourced, not executed.
# Hooks receive the event as JSON on stdin; we parse it with python3 (preinstalled on Ubuntu/WSL2).

HOOK_INPUT="$(cat)"

# json_field <dotted.path>  -> prints the value or empty string
json_field() {
  HOOK_INPUT="$HOOK_INPUT" python3 -I -c '
import json, os, sys
try:
    d = json.loads(os.environ["HOOK_INPUT"])
except Exception:
    sys.exit(0)
for part in sys.argv[1].split("."):
    d = d.get(part) if isinstance(d, dict) else None
    if d is None:
        sys.exit(0)
print(d if not isinstance(d, bool) else str(d).lower())
' "$1"
}

PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$(pwd)}"

# rel_path <abs-or-rel path> -> path relative to the project root
rel_path() {
  local p="$1"
  case "$p" in
    "$PROJECT_DIR"/*) printf '%s\n' "${p#"$PROJECT_DIR"/}" ;;
    *) printf '%s\n' "$p" ;;
  esac
}
