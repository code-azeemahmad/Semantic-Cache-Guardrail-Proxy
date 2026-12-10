---
name: failure-drill
description: Run one acceptance test or failure drill (AT-1 to AT-10, e.g. primary model failure, Qdrant or Redis stopped, overload, interrupted stream) and record the measured result in docs/failure-modes.md. Use in Phase 9 or before a release tag.
argument-hint: "[AT-1..AT-10 | all]"
disable-model-invocation: true
---

# Failure drill

Drill requested: `$ARGUMENTS`. Definitions and pass criteria: `docs/testing.md` §5; procedures: `docs/failure-modes.md` §3.

1. **Preflight.** `make up`, proxy running, `curl -s localhost:8000/readyz` all ok, `ollama ps` shows 100% GPU. Note commit (`git rev-parse --short HEAD`) and time.
2. **Tell the user** which containers you will stop/start before doing it. Only stop/start; never `down -v` or delete volumes.
3. **Run** the drill:
   - AT-1: set `PRIMARY_MODEL` to a nonexistent name (not `ollama stop`, which reloads the model); count requests until the breaker opens; confirm `X-Model-Used` is the fallback; restore and confirm recovery after cooldown.
   - AT-2 / AT-10: `uv run --project proxy pytest -m e2e proxy/tests/e2e/test_failures.py -k <qdrant|redis>`.
   - AT-3, AT-4, AT-5, AT-8: integration tests (`uv run --project proxy pytest proxy/tests/integration -q -k <name>`).
   - AT-6: `make load-overload`; check 429/503 + `Retry-After` within 1 s, no request > 12 s, flat memory.
   - AT-7, AT-9: delegate to `/eval-sweep` results.
4. **Restore** everything you changed (config, containers) and confirm `/readyz` is back to ok.
5. **Record** in `docs/failure-modes.md` §4: date, commit, pass/fail, numbers, evidence path (save Grafana screenshots to `docs/img/`). Update `progress.md`.
6. **If it fails,** do not weaken the criteria or skip the test. Report what failed with output, propose a fix as a task in `tasks.md`, and ask the user before changing breaker or limiter thresholds.
