#!/usr/bin/env bash
# Stop: before Claude finishes, run the fast unit tests if Python changed since the last check.
# Blocks once with the failure tail; does not loop, because the same tree state is never re-checked.
set -u
source "$(dirname "$0")/_lib.sh"

[ "$(json_field stop_hook_active)" = "true" ] && exit 0
[ -d "$PROJECT_DIR/proxy/tests/unit" ] || exit 0
command -v uv >/dev/null 2>&1 || exit 0
cd "$PROJECT_DIR" || exit 0
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || exit 0

state="$( { git diff HEAD -- 'proxy/*.py' 'proxy/*.lua' 2>/dev/null; git ls-files --others --exclude-standard -- 'proxy/*.py' | xargs -r cat 2>/dev/null; } | sha256sum | cut -d' ' -f1)"
stamp_dir="${TMPDIR:-/tmp}/semantic-gateway-hooks"
mkdir -p "$stamp_dir"
stamp="$stamp_dir/last-unit-check"
[ -f "$stamp" ] && [ "$(cat "$stamp")" = "$state" ] && exit 0
printf '%s' "$state" > "$stamp"

# Nothing changed relative to HEAD: nothing to verify
[ -z "$(git status --porcelain -- proxy 2>/dev/null)" ] && exit 0

out="$(timeout 240 uv run --quiet --project proxy pytest proxy/tests/unit -q -x 2>&1)"
rc=$?
if [ $rc -ne 0 ] && [ $rc -ne 5 ]; then   # 5 = no tests collected
  reason="Unit tests fail (exit $rc). Fix them, or tell the user why they are left failing, before finishing. Tail:
$(printf '%s\n' "$out" | tail -n 25)"
  REASON="$reason" python3 -I -c 'import json,os; print(json.dumps({"decision":"block","reason":os.environ["REASON"]}))'
fi
exit 0
