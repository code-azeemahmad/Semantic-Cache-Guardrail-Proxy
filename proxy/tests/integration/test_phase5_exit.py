"""T5.7, Phase 5 exit (docs/implementation-plan.md): paraphrases hit and near-misses miss over
the whole gateway, with real embeddings.

The gateway runs with its real lifespan (Postgres, Redis, Qdrant containers; spaCy PII + NER)
in front of the mock Ollama, which scripts the chat answers but forwards `/api/embed` to a real
Ollama with `nomic-embed-text` (skipped when that is not available, e.g. in CI). For each
labelled pair of `eval/data/` (T5.3), question A is asked and written to L1 and L2, then
question B is asked: HIT-L2 is a hit; the tenant's cache is flushed before the next pair, so
pairs never see each other's entries. Defaults: threshold 0.90, verifier off.

Exit bar: no near-miss is served A's answer (PRD: wrong-hit rate <= 2% on the near-miss set;
2% of 46 rounds down to 0), and paraphrases do hit (a regression floor; the hit rate itself is
what Phase 8's threshold sweep tunes). The numbers are printed and recorded in progress.md.
The other exit rows are tested elsewhere: the 49 near-miss unit rows (`test_mismatch.py`),
tenant B MISS on L1 and L2, the 1-second TTL and a stopped Qdrant (`test_phase5_isolation.py`).

Only the T5.3 rows (`source == "T5.3 unit table"`) are used, so growing the eval files in Phase 8
(T8.1) does not move this past gate; the full set is measured by `eval/sweep.py` (AT-9).
"""

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration.test_phase5_isolation import ADMIN, Stack, Tenant, running

pytestmark = [
    pytest.mark.integration,
    pytest.mark.filterwarnings("ignore::DeprecationWarning"),
]

OLLAMA_URL = os.environ.get("EXIT_OLLAMA_URL", "http://localhost:11434")
EMBED_MODEL = "nomic-embed-text"
DATA = Path(__file__).resolve().parents[3] / "eval" / "data"
PARAPHRASE_HIT_FLOOR = 0.5  # measured 12/20 at 0.90 (T5.5); a floor, not the target
WRITE_WAIT_S = 5.0
WRITE_ATTEMPTS = 3  # an embed over L2_TIMEOUT_MS (CPU contention) leaves nothing to write
PHASE5_SOURCE = "T5.3 unit table"


def pairs(name: str) -> list[dict[str, Any]]:
    lines = (DATA / name).read_text().splitlines()
    rows = [json.loads(line) for line in lines if line.strip()]
    return [row for row in rows if row["source"] == PHASE5_SOURCE]


def real_embeddings_available() -> bool:
    try:
        tags = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=2).json()
    except (httpx.HTTPError, ValueError):
        return False
    return any(m.get("name", "").split(":")[0] == EMBED_MODEL for m in tags.get("models", []))


@pytest.fixture
async def stack(
    engine: AsyncEngine, database_url: str, redis_url: str, qdrant_url: str
) -> AsyncIterator[Stack]:
    if not real_embeddings_available():
        pytest.skip(f"{EMBED_MODEL} not available at {OLLAMA_URL}")
    async with httpx.AsyncClient(base_url=OLLAMA_URL, timeout=60) as ollama:  # load the model
        warm = await ollama.post("/api/embed", json={"model": EMBED_MODEL, "input": "warm up"})
        assert warm.status_code == 200, warm.text
    async with running(database_url, redis_url, qdrant_url, embed_upstream=OLLAMA_URL) as s:
        yield s


async def points(stack: Stack, tenant: Tenant) -> int:
    return sum(p["tenant_id"] == tenant.id for p in await stack.payloads())


async def outcome(stack: Stack, tenant: Tenant, pair: dict[str, Any]) -> str:
    """Ask A (written to L2), then B; return B's X-Cache. Flushes the tenant afterwards."""
    before = await points(stack, tenant)
    for attempt in range(WRITE_ATTEMPTS):
        extra = {"cache": "refresh"} if attempt else {}  # refresh: no read, writes again
        first = await stack.ask(tenant, pair["a"], **extra)
        assert first == "MISS", (pair["category"], first)
        deadline = time.monotonic() + WRITE_WAIT_S
        while await points(stack, tenant) <= before and time.monotonic() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        if await points(stack, tenant) > before:
            break
    else:
        pytest.fail(f"L2 write missing after {WRITE_ATTEMPTS} attempts ({pair['category']})")
    second = await stack.ask(tenant, pair["b"])
    flushed = await stack.http.post(f"/admin/tenants/{tenant.id}/cache/flush", headers=ADMIN)
    assert flushed.status_code == 200, flushed.text
    return second


async def test_paraphrases_hit_and_near_misses_miss(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = await stack.tenant("exit")
    paraphrases = pairs("paraphrases.jsonl")
    near_misses = pairs("near_misses.jsonl")

    para = [await outcome(stack, tenant, pair) for pair in paraphrases]
    near = [await outcome(stack, tenant, pair) for pair in near_misses]

    para_hits = para.count("HIT-L2")
    wrong = [p["category"] for p, status in zip(near_misses, near, strict=True) if status != "MISS"]
    with capsys.disabled():
        print(
            f"\n[T5.7] paraphrases HIT-L2 {para_hits}/{len(para)}; "
            f"near-misses served A's answer {len(wrong)}/{len(near)} {wrong}"
        )
    assert set(para) <= {"HIT-L2", "MISS"}
    assert wrong == []
    assert para_hits >= PARAPHRASE_HIT_FLOOR * len(paraphrases)


async def test_the_roadmap_example_30_vs_60_days_misses(stack: Stack) -> None:
    tenant = await stack.tenant("exit")
    pair = {
        "a": "Is the refund window 30 days?",
        "b": "Is the refund window 60 days?",
        "category": "numbers",
    }

    assert await outcome(stack, tenant, pair) == "MISS"
