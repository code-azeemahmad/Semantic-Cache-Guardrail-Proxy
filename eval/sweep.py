"""Semantic-cache threshold sweep (T8.2, docs/evaluation.md sections 2 and 3).

    uv run --project proxy --group eval python eval/sweep.py [--no-verifier] [--no-cache]

Each labelled pair is one eligible request: `a` is the cached prompt, `b` the incoming query.
Everything is the production L2 step (pipeline/l2.py) without Qdrant:
  - text: `normalize_text`, as the orchestrator's `prompt_norm`
  - vector: the gateway's `OllamaEmbedder` (EMBED_MODEL, `search_query: ` prefix, dimension
    check); similarity is cosine, accepted at score >= threshold, as Qdrant's score_threshold
  - guard: `check_mismatch(b, a, entities)` with the NER-only `SPACY_MODEL` extractor
  - verifier: the gateway's `Verifier` (VERIFIER_MODEL, 1.5 s deadline), called only when
    `should_verify(score, threshold, band)`, after the guard, as in production

Sweep: thresholds 0.80-0.98 in 0.01 steps, guard off and on. The chosen threshold is the one
with the highest QQP-duplicate hit rate whose near-miss wrong-hit rate is <= 2% with the guard
on (ties: the higher threshold). Then verifier configurations around it: thresholds from
chosen - 0.05 up to chosen, bands 0.02 / 0.05 / 0.10.

Outputs in `eval/report/`: sweep.csv (one row per configuration), pairs.csv (one row per pair:
id, group, label, category, score, guard reason, verdict, source; no text), summary.json (setup, chosen
threshold, verifier latency). Vectors and verdicts (with each call's latency) are cached under `eval/data/cache/`
(git-ignored), keyed by model and text, so a rerun reproduces the same numbers; `--no-cache`
recomputes everything. Every run re-embeds a few cached texts and records the drift.
"""

import argparse
import asyncio
import csv
import hashlib
import json
import math
import platform
import statistics
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

import httpx
from build_dataset import DATA, MANIFEST, SEED, read_jsonl
from gateway.cache.entities import shared_entity_extractor
from gateway.cache.keys import normalize_text
from gateway.cache.mismatch import check_mismatch
from gateway.cache.verifier import Verifier, VerifyOutcome, should_verify
from gateway.config import Settings
from gateway.providers.embeddings import QUERY_PREFIX, OllamaEmbedder
from gateway.providers.ollama import OllamaProvider

THRESHOLDS: Final = tuple(round(0.80 + 0.01 * i, 2) for i in range(19))
NEAR_MISS_LIMIT: Final = 0.02
VERIFY_BANDS: Final = (0.02, 0.05, 0.10)
VERIFY_BELOW: Final = (
    0.05  # verifier configurations start this far below the chosen threshold
)
EMBED_TIMEOUT_S: Final = (
    30.0  # the eval waits for cold loads; production uses L2_TIMEOUT_MS
)
DRIFT_SAMPLE: Final = 20
GROUPS: Final = {  # file -> (group, label)
    "qqp_duplicates.jsonl": ("qqp_dup", "same"),
    "paraphrases.jsonl": ("paraphrase", "same"),
    "qqp_non_duplicates.jsonl": ("qqp_non", "different"),
    "near_misses.jsonl": ("near_miss", "different"),
}
REPORT: Final = Path(__file__).resolve().parent / "report"
CACHE: Final = DATA / "cache"


@dataclass(frozen=True, slots=True)
class Scored:
    id: str  # file:line
    group: str
    label: str
    category: str
    score: float
    guard: str | None  # mismatch reason, None when the guard lets it through
    verdict: str | None = None  # verifier outcome, when it was asked
    source: str = ""  # who wrote the pair (T5.3 / T8.1 / T8.2 held-out) or the QQP row


# --- pure: acceptance and rates -------------------------------------------------------------


def accepted(s: Scored, threshold: float, guard: bool, band: float = 0.0) -> bool:
    """The production decision for one request with one stored candidate."""
    if s.score < threshold:
        return False
    if guard and s.guard is not None:
        return False
    if should_verify(s.score, threshold, band):
        return s.verdict == VerifyOutcome.SAME.value
    return True


def needs_verdict(s: Scored, threshold: float, band: float) -> bool:
    return (
        s.score >= threshold
        and s.guard is None
        and should_verify(s.score, threshold, band)
    )


def rates(
    scored: Sequence[Scored], threshold: float, guard: bool, band: float = 0.0
) -> dict[str, Any]:
    """One sweep.csv row. hit = accepted / pairs for the `same` groups; wrong = the same for the
    `different` groups; wrong_share = wrong hits / all eligible requests (all pairs)."""
    row: dict[str, Any] = {"guard": guard, "threshold": threshold, "verify_band": band}
    wrong = 0
    for group, label in GROUPS.values():
        members = [s for s in scored if s.group == group]
        hits = sum(accepted(s, threshold, guard, band) for s in members)
        row[f"{group}_accepted"] = hits
        row[f"{group}_total"] = len(members)
        row[f"{group}_rate"] = round(hits / len(members), 4) if members else 0.0
        wrong += hits if label == "different" else 0
    row["wrong_share"] = round(wrong / len(scored), 4) if scored else 0.0
    row["verify_calls"] = (
        sum(needs_verdict(s, threshold, band) for s in scored) if band else 0
    )
    return row


def sweep(scored: Sequence[Scored]) -> list[dict[str, Any]]:
    return [rates(scored, t, guard) for guard in (False, True) for t in THRESHOLDS]


def choose(
    rows: Iterable[dict[str, Any]], limit: float = NEAR_MISS_LIMIT
) -> dict[str, Any] | None:
    """Guard on, near-miss wrong-hit <= limit, highest QQP-duplicate hit rate, then the higher
    threshold (the safer of two equal choices). None when no threshold meets the limit."""
    allowed = [
        r
        for r in rows
        if r["guard"] and not r["verify_band"] and r["near_miss_rate"] <= limit
    ]
    if not allowed:
        return None
    return max(allowed, key=lambda r: (r["qqp_dup_rate"], r["threshold"]))


def verifier_configs(chosen: float) -> list[tuple[float, float]]:
    return [
        (t, band)
        for t in THRESHOLDS
        if chosen - VERIFY_BELOW - 1e-9 <= t <= chosen + 1e-9
        for band in VERIFY_BANDS
    ]


def verdict_window(chosen: float) -> tuple[float, float]:
    """Scores any verifier configuration may send to the verifier: [low, high)."""
    return chosen - VERIFY_BELOW - 1e-9, chosen + max(VERIFY_BANDS)


def cosine(u: Sequence[float], v: Sequence[float]) -> float:
    """Pure Python (no numpy: CI imports this module without the eval group)."""
    dot = math.fsum(a * b for a, b in zip(u, v, strict=True))
    return dot / (
        math.sqrt(math.fsum(a * a for a in u)) * math.sqrt(math.fsum(b * b for b in v))
    )


def percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    return (
        ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]
        if ordered
        else math.nan
    )


# --- I/O ------------------------------------------------------------------------------------


def load_pairs() -> list[dict[str, Any]]:
    """Every dataset row with its id and group, after checking the files against the manifest."""
    files = json.loads(MANIFEST.read_text())["files"]
    pairs = []
    for name, (group, label) in GROUPS.items():
        path = DATA / name
        if not path.exists():
            sys.exit(f"{name} missing: run eval/build_dataset.py first")
        if hashlib.sha256(path.read_bytes()).hexdigest() != files[name]["sha256"]:
            sys.exit(
                f"{name} differs from manifest.json: rebuild with eval/build_dataset.py"
            )
        for line, row in enumerate(read_jsonl(path), start=1):
            assert row["label"] == label, f"{name}:{line}"
            pairs.append({**row, "id": f"{name}:{line}", "group": group})
    return pairs


class JsonCache:
    """{key: value} on disk, written at the end (or never, with --no-cache)."""

    def __init__(self, path: Path, enabled: bool) -> None:
        self.path, self.enabled = path, enabled
        self.data: dict[str, Any] = (
            json.loads(path.read_text()) if enabled and path.exists() else {}
        )

    def save(self) -> None:
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, sort_keys=True))


def key(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


async def embed_all(
    embedder: OllamaEmbedder, model: str, texts: Sequence[str], cache: JsonCache
) -> dict[str, tuple[float, ...]]:
    todo = [
        t
        for t in dict.fromkeys(texts)
        if key(model, QUERY_PREFIX + t) not in cache.data
    ]
    print(f"embeddings: {len(set(texts))} texts, {len(todo)} to compute")
    began = time.perf_counter()
    for n, text in enumerate(todo, start=1):
        cache.data[key(model, QUERY_PREFIX + text)] = list(await embedder.embed(text))
        if n % 250 == 0:
            print(f"  {n}/{len(todo)} ({time.perf_counter() - began:.0f} s)")
    return {t: tuple(cache.data[key(model, QUERY_PREFIX + t)]) for t in texts}


async def drift(
    embedder: OllamaEmbedder, vectors: dict[str, tuple[float, ...]]
) -> float:
    """Largest 1 - cosine between a cached vector and a fresh one, over a fixed sample."""
    sample = sorted(vectors)[:DRIFT_SAMPLE]
    fresh = [await embedder.embed(t) for t in sample]
    return max(1 - cosine(vectors[t], f) for t, f in zip(sample, fresh, strict=True))


async def ask_verifier(
    verifier: Verifier,
    model: str,
    pending: list[tuple[int, str, str]],
    cache: JsonCache,
) -> tuple[dict[int, str], list[float]]:
    """Verdicts for (index, query, candidate) and the latency in ms of every pair's call.
    Both are cached together, so a rerun from the cache reports the same latency."""
    todo = [p for p in pending if key(model, p[1], p[2]) not in cache.data]
    print(f"verifier: {len(pending)} pairs in the window, {len(todo)} to ask")
    for n, (_, query, candidate) in enumerate(todo, start=1):
        began = time.perf_counter()
        outcome = await verifier.verify(query, candidate)
        ms = round((time.perf_counter() - began) * 1000, 1)
        cache.data[key(model, query, candidate)] = {"verdict": outcome.value, "ms": ms}
        if n % 100 == 0:
            print(f"  {n}/{len(todo)}")
    answers = {i: cache.data[key(model, q, c)] for i, q, c in pending}
    return {i: a["verdict"] for i, a in answers.items()}, [
        a["ms"] for a in answers.values()
    ]


def write_csv(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def setup_info(settings: Settings, ollama_version: str) -> dict[str, Any]:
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
        "seed": SEED,
        "manifest_sha256": hashlib.sha256(MANIFEST.read_bytes()).hexdigest(),
        "embed_model": settings.embed_model,
        "embed_dim": settings.embed_dim,
        "verifier_model": settings.verifier_model,
        "spacy_model": settings.spacy_model,
        "ollama_version": ollama_version,
        "cpu": cpu,
        "memory_gib": round(mem_kb / 1024**2, 1),
        "platform": platform.platform(),
    }


def guard_reason(query: str, candidate: str, entities: dict[str, Any]) -> str | None:
    result = check_mismatch(query, candidate, entities[query], entities[candidate])
    if not result.mismatch:
        return None
    return result.reason.value if result.reason is not None else "uncertain"


def score_pairs(
    pairs: Sequence[dict[str, Any]],
    vectors: dict[str, tuple[float, ...]],
    spacy_model: str,
) -> list[Scored]:
    print("NER + mismatch guard ...")
    unique = list(dict.fromkeys(t for p in pairs for t in (p["a"], p["b"])))
    found = shared_entity_extractor(spacy_model).extract_sync(unique)
    entities = dict(zip(unique, found, strict=True))
    return [
        Scored(
            id=p["id"],
            group=p["group"],
            label=p["label"],
            category=p["category"],
            score=round(cosine(vectors[p["a"]], vectors[p["b"]]), 6),
            guard=guard_reason(p["b"], p["a"], entities),
            source=p["source"],
        )
        for p in pairs
    ]


async def add_verdicts(
    client: httpx.AsyncClient,
    settings: Settings,
    pairs: Sequence[dict[str, Any]],
    scored: list[Scored],
    chosen: float,
    use_cache: bool,
) -> tuple[list[Scored], list[float]]:
    """Ask the verifier about every guard-passing pair any verifier configuration may send."""
    low, high = verdict_window(chosen)
    pending = [
        (i, pairs[i]["b"], pairs[i]["a"])
        for i, s in enumerate(scored)
        if s.guard is None and low <= s.score < high
    ]
    provider = OllamaProvider(client, settings.ttft_timeout_s, settings.total_timeout_s)
    model = settings.verifier_model
    cache = JsonCache(CACHE / f"verify_{key(model)[:12]}.json", use_cache)
    verdicts, latency = await ask_verifier(
        Verifier(provider, model), model, pending, cache
    )
    cache.save()
    with_verdicts = [
        Scored(**{**asdict(s), "verdict": verdicts.get(i)})
        for i, s in enumerate(scored)
    ]
    return with_verdicts, latency


async def run(use_verifier: bool, use_cache: bool) -> int:
    settings = Settings()
    pairs = load_pairs()
    for p in pairs:
        p["a"], p["b"] = normalize_text(p["a"]), normalize_text(p["b"])
    texts = [t for p in pairs for t in (p["a"], p["b"])]
    latency: list[float] = []
    async with httpx.AsyncClient(
        base_url=settings.ollama_base_url, timeout=60
    ) as client:
        version = (await client.get("/api/version")).json().get("version", "?")
        model = settings.embed_model
        embedder = OllamaEmbedder(client, model, settings.embed_dim, EMBED_TIMEOUT_S)
        vec_cache = JsonCache(CACHE / f"embed_{key(model)[:12]}.json", use_cache)
        vectors = await embed_all(embedder, model, texts, vec_cache)
        vec_cache.save()
        max_drift = await drift(embedder, vectors)
        scored = score_pairs(pairs, vectors, settings.spacy_model)
        rows = sweep(scored)
        best = choose(rows)
        if best is not None and use_verifier:
            scored, latency = await add_verdicts(
                client, settings, pairs, scored, best["threshold"], use_cache
            )
            rows += [
                rates(scored, t, True, b)
                for t, b in verifier_configs(best["threshold"])
            ]
    write_outputs(rows, scored, settings, version, max_drift, best, latency)
    print_table(rows, best)
    return 0 if best is not None else 1


def write_outputs(
    rows: Sequence[dict[str, Any]],
    scored: Sequence[Scored],
    settings: Settings,
    version: str,
    max_drift: float,
    best: dict[str, Any] | None,
    latency: Sequence[float],
) -> None:
    REPORT.mkdir(exist_ok=True)
    write_csv(REPORT / "sweep.csv", rows)
    write_csv(REPORT / "pairs.csv", [asdict(s) for s in scored])
    summary = {
        "setup": setup_info(settings, version),
        "embedding_drift_max": max_drift,
        "chosen": best,
        "verifier_calls": len(latency),
        "verifier_latency_ms": {
            "p50": round(statistics.median(latency), 1) if latency else None,
            "p95": round(percentile(latency, 0.95), 1) if latency else None,
        },
    }
    (REPORT / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n"
    )


def print_table(rows: Sequence[dict[str, Any]], best: dict[str, Any] | None) -> None:
    print(
        f"\n{'guard':<6}{'t':>6}{'band':>6}{'qqp_dup':>9}{'para':>7}{'qqp_non':>9}{'near':>7}{'share':>7}"
    )
    for r in rows:
        print(
            f"{'on' if r['guard'] else 'off':<6}{r['threshold']:>6.2f}{r['verify_band']:>6.2f}"
            f"{r['qqp_dup_rate']:>9.3f}{r['paraphrase_rate']:>7.3f}{r['qqp_non_rate']:>9.3f}"
            f"{r['near_miss_rate']:>7.3f}{r['wrong_share']:>7.3f}"
        )
    print(
        f"\nchosen: {best['threshold'] if best else 'none meets the near-miss limit'}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--no-verifier", action="store_true", help="skip the verifier configs"
    )
    parser.add_argument(
        "--no-cache", action="store_true", help="recompute vectors and verdicts"
    )
    args = parser.parse_args()
    return asyncio.run(run(not args.no_verifier, not args.no_cache))


if __name__ == "__main__":
    sys.exit(main())
