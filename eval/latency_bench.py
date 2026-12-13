"""Latency by cache status through the real gateway (T8.4, AT-7; docs/evaluation.md §4).

Sends 200 non-streaming requests, one at a time, to a running gateway (`make up` + `make dev`)
in front of real Ollama, and records client-side latency per `X-Cache` value. AT-7: the HIT-L2
p95 must be at least 10x faster than the MISS p95. Writes eval/report/latency.json, which
eval/make_report.py turns into the report's latency section.

    API_KEY=... uv run --project proxy python eval/latency_bench.py [--requests 200]

The traffic comes from the hand-written paraphrase pairs (eval/data/paraphrases.jsonl). For each
pair it asks `a` (a miss: the model answers and the answer is stored), then `b` (an L2 hit when
the pair scores above the tenant's threshold and passes the mismatch guard, else a miss), then
`a` again (an L1 hit); after the last pair it repeats the `a` prompts until the count is reached.
The status recorded is always the gateway's `X-Cache` header, never the plan's expectation.

Each run puts a fresh tag in the system prompt. The system prompt is part of the L1 key and of
the L2 scope, so a run never hits answers cached by an earlier one and needs no admin flush.

Settings come from the environment, never the command line: API_KEY (required, a tenant key from
scripts/create_key.py; never printed), BASE_URL (default http://127.0.0.1:8000), OLLAMA_URL
(default http://127.0.0.1:11434, read only for its version). Requests start at least
MIN_INTERVAL_S apart, under the default 60 requests/minute policy; a 429 or 503 waits
Retry-After and is retried (counted as a shed, not timed). No prompt, answer or key is printed or
written: latency.json has only counts, timings and the setup.
"""

import argparse
import json
import math
import os
import platform
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

import httpx

ROOT = Path(__file__).resolve().parents[1]
PARAPHRASES = ROOT / "eval" / "data" / "paraphrases.jsonl"
OUT = ROOT / "eval" / "report" / "latency.json"
DEFAULT_REQUESTS = 200
MIN_INTERVAL_S = 1.05  # default policy: rpm 60, burst 10
MAX_TOKENS = 96  # room for a one-sentence answer; a truncated one is never cached
TIMEOUT_S = 130.0  # longer than the gateway's TOTAL_TIMEOUT_S (120 s)
CONNECT_TIMEOUT_S = (
    5.0  # under WSL a closed local port can time out instead of refusing
)
MAX_RETRY_AFTER_S = 60.0
MAX_SHEDS = 20
AT7_FACTOR = 10.0
STATUS_ORDER = ("HIT-L1", "HIT-L2", "MISS", "MISS-FALLBACK", "BYPASS", "INELIGIBLE")
PRELOAD_TIMEOUT_S = 300.0  # a cold model load from disk on CPU


class Planned(NamedTuple):
    text: str
    expect: str  # what the plan aims for; the header decides what is recorded


# --- pure -----------------------------------------------------------------------------------


def build_plan(pairs: Sequence[dict[str, Any]], n: int) -> list[Planned]:
    if n < 1 or not pairs:
        raise ValueError("need at least one request and one pair")
    plan = [
        step
        for pair in pairs
        for step in (
            Planned(pair["a"], "MISS"),
            Planned(pair["b"], "HIT-L2"),
            Planned(pair["a"], "HIT-L1"),
        )
    ]
    i = 0
    while len(plan) < n:
        plan.append(Planned(pairs[i % len(pairs)]["a"], "HIT-L1"))
        i += 1
    return plan[:n]


def classify(x_cache: str | None, model_used: str | None, primary: str) -> str:
    """The `X-Cache` value, except that a miss answered by any model but the primary is
    MISS-FALLBACK: fallback answers are never cached, and timing them as misses would hide that
    the primary was down."""
    status = x_cache or "none"
    if status == "MISS" and model_used is not None and model_used != primary:
        return "MISS-FALLBACK"
    return status


def percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    return (
        ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]
        if ordered
        else math.nan
    )


def summarize(
    results: Sequence[tuple[str, float]],
) -> dict[str, dict[str, float | int]]:
    by: dict[str, list[float]] = {}
    for status, ms in results:
        by.setdefault(status, []).append(ms)
    order = [s for s in STATUS_ORDER if s in by] + sorted(set(by) - set(STATUS_ORDER))
    return {
        s: {
            "n": len(by[s]),
            "p50_ms": round(percentile(by[s], 0.50), 1),
            "p95_ms": round(percentile(by[s], 0.95), 1),
        }
        for s in order
    }


def at7(by_status: dict[str, dict[str, Any]]) -> dict[str, Any]:
    l2, miss = by_status.get("HIT-L2"), by_status.get("MISS")
    if not l2 or not miss or l2["p95_ms"] <= 0:
        return {"ratio": None, "passed": None}
    ratio = miss["p95_ms"] / l2["p95_ms"]
    return {"ratio": round(ratio, 1), "passed": ratio >= AT7_FACTOR}


def retry_after(value: str | None) -> float:
    try:
        seconds = float(value) if value is not None else math.nan
    except ValueError:
        seconds = math.nan
    if math.isnan(seconds) or seconds < 0:
        return 1.0
    return min(seconds, MAX_RETRY_AFTER_S)


def system_prompt(run_id: str) -> str:
    return f"Answer in one short sentence. (latency bench {run_id})"


def note(
    by_status: dict[str, dict[str, Any]],
    verdict: dict[str, Any],
    setup: dict[str, Any],
    *,
    requests: int,
    sheds: int,
    errors: int,
) -> str:
    if verdict["passed"] is None:
        result = "AT-7 not decided: the run had no HIT-L2 or no MISS."
    else:
        word = "passes" if verdict["passed"] else "fails"
        result = (
            f"AT-7 {word}: MISS p95 / HIT-L2 p95 = {verdict['ratio']:.1f}x "
            f"(needs ≥ {AT7_FACTOR:.0f}x)."
        )
    return (
        f"{requests} requests, one at a time, client-side latency per `X-Cache` "
        f"({sheds} shed and retried, {errors} errors). {result} "
        f"Primary model {setup['primary_model']} on Ollama {setup['ollama_version']}, "
        f"threshold {setup['threshold']:.2f} (--threshold); {setup['cpu']}, "
        f"{setup['memory_gib']} GiB, {setup['platform']}. "
        "MISS-FALLBACK (if any) is a miss the fallback model answered: never cached, and not "
        "counted as MISS. Misses include the model's answer; hits include the embedding (L2) and Redis "
        "(L1). Reproduce: `make bench` (docs/evaluation.md §4)."
    )


# --- I/O ------------------------------------------------------------------------------------


def load_pairs() -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in PARAPHRASES.read_text().splitlines()
        if line.strip()
    ]


def hardware() -> dict[str, Any]:
    cpu = next(
        (
            line.split(":", 1)[1].strip()
            for line in Path("/proc/cpuinfo").read_text().splitlines()
            if line.startswith("model name")
        ),
        platform.processor(),
    )
    mem_kb = next(
        int(line.split()[1])
        for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith("MemTotal")
    )
    return {
        "cpu": cpu,
        "memory_gib": round(mem_kb / 1024**2, 1),
        "platform": platform.platform(),
    }


def primary_model(client: httpx.Client) -> str:
    response = client.get("/v1/models")
    if response.status_code != 200:
        raise SystemExit(
            f"gateway not ready or key rejected: /v1/models {response.status_code}"
        )
    names = [m["id"] for m in response.json()["data"] if m["id"] != "default"]
    return names[0] if names else "default"


def preload(url: str, generate_model: str, embed_model: str) -> None:
    """Load both models in Ollama directly: a cold load through the gateway outlasts its
    timeouts, and the router then answers from the fallback (runbook)."""
    try:
        httpx.post(
            f"{url}/api/generate",
            json={"model": generate_model, "keep_alive": "30m"},
            timeout=PRELOAD_TIMEOUT_S,
        ).raise_for_status()
        httpx.post(
            f"{url}/api/embed",
            json={"model": embed_model, "input": "warm", "keep_alive": "30m"},
            timeout=PRELOAD_TIMEOUT_S,
        ).raise_for_status()
    except httpx.HTTPError as exc:
        raise SystemExit(
            f"could not load models in Ollama: {type(exc).__name__}"
        ) from None


def ollama_version(url: str) -> str:
    try:
        return str(httpx.get(f"{url}/api/version", timeout=5).json()["version"])
    except (httpx.HTTPError, KeyError, ValueError):
        return "unknown"


class Bench:
    def __init__(self, client: httpx.Client, system: str, primary: str) -> None:
        self.client, self.system, self.primary = client, system, primary
        self.sheds = self.errors = 0
        self.last_start = 0.0

    def ask(self, text: str) -> tuple[str, float] | None:
        """One request, retried after a shed; (X-Cache, ms) or None on an error."""
        body = {
            "model": "default",
            "messages": [
                {"role": "system", "content": self.system},
                {"role": "user", "content": text},
            ],
            "temperature": 0,
            "max_tokens": MAX_TOKENS,
        }
        while True:
            time.sleep(max(0.0, self.last_start + MIN_INTERVAL_S - time.monotonic()))
            self.last_start = time.monotonic()
            start = time.perf_counter()
            try:
                response = self.client.post("/v1/chat/completions", json=body)
            except (
                httpx.ReadTimeout
            ):  # a stuck request is an error, not the end of the run
                self.errors += 1
                print("  read timeout", file=sys.stderr)
                return None
            ms = (time.perf_counter() - start) * 1000
            if response.status_code in (429, 503) and self.sheds < MAX_SHEDS:
                self.sheds += 1
                time.sleep(retry_after(response.headers.get("Retry-After")))
                continue
            if response.status_code != 200:
                self.errors += 1
                print(f"  HTTP {response.status_code}", file=sys.stderr)
                return None
            status = classify(
                response.headers.get("X-Cache"),
                response.headers.get("X-Model-Used"),
                self.primary,
            )
            return status, ms


def run(n: int, threshold: float, embed_model: str) -> dict[str, Any]:
    key = os.environ.get("API_KEY", "")
    if not key:
        raise SystemExit("Set API_KEY to a tenant key (scripts/create_key.py).")
    base = os.environ.get("BASE_URL", "http://127.0.0.1:8000")
    headers = {"Authorization": f"Bearer {key}"}
    with httpx.Client(
        base_url=base,
        headers=headers,
        timeout=httpx.Timeout(TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
    ) as client:
        primary = primary_model(client)
        ollama = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
        print(f"  loading {primary} and {embed_model} in Ollama", file=sys.stderr)
        preload(ollama, primary, embed_model)
        setup = hardware() | {
            "primary_model": primary,
            "embed_model": embed_model,
            "ollama_version": ollama_version(ollama),
            "threshold": threshold,
        }
        run_id = uuid.uuid4().hex[:8]
        bench = Bench(client, system_prompt(run_id), primary)
        warm = bench.ask(f"Warm-up {run_id}: say ready.")  # not counted
        if warm is None or warm[0] == "MISS-FALLBACK":
            raise SystemExit(
                f"the warm-up was not answered by {primary}: the primary timed out or its "
                "breaker is open (FM-16). Load it in Ollama, restart the gateway, run again."
            )
        bench.sheds = bench.errors = 0
        results: list[tuple[str, float]] = []
        for i, step in enumerate(build_plan(load_pairs(), n), 1):
            got = bench.ask(step.text)
            if got is not None:
                results.append(got)
            if i % 20 == 0:
                print(f"  {i}/{n}", file=sys.stderr)
    by_status = summarize(results)
    verdict = at7(by_status)
    return {
        "by_status": by_status,
        "at7": verdict,
        "requests": n,
        "sheds": bench.sheds,
        "errors": bench.errors,
        "setup": setup,
        "note": note(
            by_status,
            verdict,
            setup,
            requests=n,
            sheds=bench.sheds,
            errors=bench.errors,
        ),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--requests", type=int, default=DEFAULT_REQUESTS)
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.90,
        help="the tenant's similarity_threshold, recorded in the setup (default 0.90)",
    )
    parser.add_argument(
        "--embed-model",
        default=os.environ.get("EMBED_MODEL", "nomic-embed-text"),
        help="loaded in Ollama before the run with the primary (default: EMBED_MODEL)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=OUT,
        help="where to write the results (default eval/report/latency.json, which the report reads)",
    )
    args = parser.parse_args(argv)
    try:
        data = run(args.requests, args.threshold, args.embed_model)
    except (
        httpx.TransportError
    ) as exc:  # gateway or Ollama not reachable: no partial file
        raise SystemExit(
            f"gateway unreachable: {type(exc).__name__} (is `make dev` running?)"
        ) from None
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    for status, v in data["by_status"].items():
        print(
            f"{status:<11} n={v['n']:<4} p50={v['p50_ms']:>9.1f} ms  p95={v['p95_ms']:>9.1f} ms"
        )
    print(data["note"])
    clean = not data["errors"] and "MISS-FALLBACK" not in data["by_status"]
    return 0 if data["at7"]["passed"] and clean else 1


if __name__ == "__main__":
    raise SystemExit(main())
