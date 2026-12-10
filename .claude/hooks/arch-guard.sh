#!/usr/bin/env bash
# PostToolUse (Edit|Write): enforce module-boundary rules from docs/folder-structure.md.
#  1. Only cache/semantic.py may import qdrant_client (tenant isolation by construction).
#  2. Model names only in config.py (no hardcoded qwen2.5 / llama3.2 / nomic-embed-text ...).
#  3. Pure modules do no I/O and take time as a parameter.
#  4. No print() in the service; use structlog.
set -u
source "$(dirname "$0")/_lib.sh"

file="$(json_field tool_input.file_path)"
[ -n "$file" ] && [ -f "$file" ] || exit 0
rel="$(rel_path "$file")"
case "$rel" in proxy/src/gateway/*.py|proxy/src/gateway/*/*.py) ;; *) exit 0 ;; esac
mod="${rel#proxy/src/gateway/}"

problems=()

if [ "$mod" != "cache/semantic.py" ] && grep -Eq '^[[:space:]]*(import|from)[[:space:]]+qdrant_client' "$file"; then
  problems+=("qdrant_client imported outside cache/semantic.py. Call the tenant-scoped functions in cache/semantic.py instead.")
fi

if [ "$mod" != "config.py" ] && grep -Eq '["'\''](qwen2\.5|llama3\.2|nomic-embed-text|phi4-mini|gemma2)' "$file"; then
  problems+=("hardcoded model name. Use settings.PRIMARY_MODEL / FALLBACK_MODEL / EMBED_MODEL / VERIFIER_MODEL from config.py.")
fi

case "$mod" in
  cache/keys.py|cache/mismatch.py|providers/breaker.py|pipeline/eligibility.py)
    if grep -Eq '^[[:space:]]*(import|from)[[:space:]]+(httpx|redis|qdrant_client|sqlalchemy|asyncpg|requests)' "$file"; then
      problems+=("$mod is a pure module: no I/O clients may be imported.")
    fi
    if grep -Eq '(time\.time|time\.monotonic|datetime\.now|datetime\.utcnow)\(' "$file"; then
      problems+=("$mod is a pure module: take 'now' as a parameter instead of reading the clock.")
    fi
    ;;
esac

if grep -Eq '^[[:space:]]*print\(' "$file"; then
  problems+=("print() in service code. Use structlog with request_id; never log prompt text.")
fi

if [ ${#problems[@]} -gt 0 ]; then
  echo "Architecture rules violated in $rel:" >&2
  for p in "${problems[@]}"; do echo "  - $p" >&2; done
  echo "If the rule itself should change, ask the user and write an ADR (/new-adr)." >&2
  exit 2
fi
exit 0
