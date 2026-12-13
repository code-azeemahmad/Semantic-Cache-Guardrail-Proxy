"""T5.6 (docs/testing.md AT-2, AT-3; phase 5 exit rows): tenant isolation on L1 and L2, a
1-second TTL, and Qdrant paused or stopped, over the real stack.

The gateway runs in this event loop with its real lifespan (Postgres 16, Redis 7 and Qdrant
v1.20.3 containers, real spaCy guardrails and NER, real Ollama clients) in front of the mock
Ollama, whose embeddings are a deterministic vector per text: the same prompt embeds the same,
different prompts are far apart. So an L2 hit is produced by deleting a prompt's L1 entry and
asking again (an L1 miss whose text is in Qdrant), which is also the positive control that L2
is consulted: tenant B's MISS on tenant A's prompts means the filter held, not that L2 was off.

Latency here is the in-process harness (each request costs ~45 ms more than across processes,
T4.6); AT-2 is judged on the *added* p95 (Qdrant down vs up), where that cost cancels.
"""

import asyncio
import random
import statistics
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

import gateway.pipeline.l2 as l2_module
from gateway.cache.semantic import COLLECTION
from gateway.config import Settings
from gateway.main import create_app
from tests.fakes.auth import TEST_ADMIN_TOKEN, TEST_PEPPER
from tests.fakes.mock_ollama import MockOllama, Script, serve_app
from tests.integration.conftest import QDRANT_IMAGE

pytestmark = [
    pytest.mark.integration,
    pytest.mark.filterwarnings("ignore::DeprecationWarning"),
]

ADMIN = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
ANSWER_CHUNKS = ("Paris is ", "the capital ", "of France.")
WRITE_WAIT_S = 5.0  # writes run after the response (background task / finish hook)
PROMPTS = 100  # AT-3
ADDED_P95_LIMIT_MS = 300.0  # AT-2
RETRY_S = 0.5  # L2_RETRY_S for the recovery test (30 s in production)
POLICY: dict[str, Any] = {
    "rpm": 100000,
    "burst": 10000,
    "daily_token_budget": 10**9,
    "max_prompt_tokens": 2000,
    "pii_mode": "redact",
    "injection_mode": "flag",
    "banned_patterns": [],
    "cache_enabled": True,
    "semantic_enabled": True,
    "similarity_threshold": 0.9,
    "verify_band": 0.0,
    "max_cache_temperature": 0.3,
    "exact_ttl_seconds": 3600,
    "semantic_ttl_seconds": 86400,
    "output_mode": "streaming",
}


def chat(content: str, **extra: Any) -> dict[str, Any]:
    return {
        "model": "default",
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
        **extra,
    }


def random_prompts(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    words = ["capital", "river", "France", "Peru", "largest", "oldest", "city", "lake", "why"]
    return sorted({" ".join(rng.choices(words, k=6)) + f" #{i}?" for i in range(count)})


@dataclass
class Tenant:
    id: str
    key: str

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"}


@dataclass
class Stack:
    http: httpx.AsyncClient
    redis: Redis
    qdrant: AsyncQdrantClient
    mock: MockOllama
    app: Any = None

    async def tenant(self, name: str, **policy: Any) -> Tenant:
        created = await self.http.post("/admin/tenants", json={"name": name}, headers=ADMIN)
        tenant_id = created.json()["id"]
        put = await self.http.put(
            f"/admin/tenants/{tenant_id}/policy", json={**POLICY, **policy}, headers=ADMIN
        )
        assert put.status_code == 200, put.text
        key = await self.http.post(
            f"/admin/tenants/{tenant_id}/keys", json={"name": "ci"}, headers=ADMIN
        )
        return Tenant(tenant_id, key.json()["key"])

    async def ask(self, tenant: Tenant, content: str, **extra: Any) -> str:
        response = await self.http.post(
            "/v1/chat/completions", json=chat(content, **extra), headers=tenant.auth
        )
        assert response.status_code == 200, response.text
        return response.headers["x-cache"]

    async def exact_keys(self, tenant: Tenant) -> list[str]:
        return [k async for k in self.redis.scan_iter(match=f"exact:{tenant.id}:*")]

    async def drop_l1(self, tenant: Tenant) -> None:
        """Wait for the tenant's (background) L1 write, then delete it: the next identical
        request misses L1 and reaches L2."""
        deadline = time.monotonic() + WRITE_WAIT_S
        while not (keys := await self.exact_keys(tenant)):  # Redis only: Qdrant may be paused
            assert time.monotonic() < deadline, "L1 write missing"
            await asyncio.sleep(0.05)
        await self.redis.delete(*keys)

    async def payloads(self) -> list[dict[str, Any]]:
        if not await self.qdrant.collection_exists(COLLECTION):
            return []
        points, _ = await self.qdrant.scroll(COLLECTION, with_payload=True, limit=10_000)
        return [p.payload or {} for p in points]

    async def wait_for(self, tenant: Tenant, l1: int, l2: int) -> None:
        deadline = time.monotonic() + WRITE_WAIT_S
        while True:
            have_l1 = len(await self.exact_keys(tenant))
            have_l2 = sum(p["tenant_id"] == tenant.id for p in await self.payloads())
            if have_l1 >= l1 and have_l2 >= l2:
                return
            assert time.monotonic() < deadline, f"writes missing: L1 {have_l1}, L2 {have_l2}"
            await asyncio.sleep(0.05)


@asynccontextmanager
async def running(
    database_url: str,
    redis_url: str,
    qdrant_url: str,
    *,
    embed_upstream: str | None = None,
    script: Script | None = None,
    **overrides: Any,
) -> AsyncIterator[Stack]:
    """The gateway with its real lifespan in front of the mock Ollama; `overrides` are
    Settings fields (e.g. `ollama_base_url` of a real Ollama, breaker timings)."""
    mock = MockOllama(script=script or Script(chunks=ANSWER_CHUNKS), embed_upstream=embed_upstream)
    async with mock.serve() as mock_url:
        settings = Settings(  # type: ignore[call-arg]
            _env_file=None,
            database_url=database_url,
            redis_url=redis_url,
            qdrant_url=qdrant_url,
            api_key_pepper=TEST_PEPPER,
            admin_token=TEST_ADMIN_TOKEN,
            **{"ollama_base_url": mock_url, **overrides},
        )
        app = create_app(settings)
        qdrant = AsyncQdrantClient(url=qdrant_url, timeout=5, check_compatibility=False)
        try:
            async with (
                serve_app(app, lifespan="on") as url,
                httpx.AsyncClient(base_url=url, timeout=30) as http,
            ):
                await app.state.redis.flushdb()
                if await qdrant.collection_exists(COLLECTION):  # a fresh store per test
                    await qdrant.delete_collection(COLLECTION)
                    await app.state.semantic.start()
                yield Stack(http, app.state.redis, qdrant, mock, app)
        finally:
            await qdrant.close()


@pytest.fixture
async def stack(
    engine: AsyncEngine, database_url: str, redis_url: str, qdrant_url: str
) -> AsyncIterator[Stack]:
    async with running(database_url, redis_url, qdrant_url) as started:
        yield started


# AT-3 needs every one of its 200 writes to land before it can check isolation. On the CPU
# laptop under load an L2 lookup can pass its 250 ms budget (no vector is stored, FM-9) and an
# output PII scan its 300 ms (the write is skipped, FM-10), so the setup misses writes and the
# test fails before it checks anything. These budgets are not what AT-3 tests; the T9.1 drills
# raise the same two.
AT3_L2_TIMEOUT_MS = 5000
AT3_GUARD_TIMEOUT_MS = 2000


@pytest.fixture
async def at3_stack(
    engine: AsyncEngine, database_url: str, redis_url: str, qdrant_url: str
) -> AsyncIterator[Stack]:
    async with running(
        database_url,
        redis_url,
        qdrant_url,
        l2_timeout_ms=AT3_L2_TIMEOUT_MS,
        guard_timeout_ms=AT3_GUARD_TIMEOUT_MS,
    ) as started:
        yield started


@pytest.fixture
def own_qdrant() -> Iterator[Any]:
    """A Qdrant container this test may pause or stop (the session one stays up)."""
    try:
        from testcontainers.community.qdrant import QdrantContainer

        container = QdrantContainer(QDRANT_IMAGE)
        container.start()
    except Exception as exc:  # noqa: BLE001 - any Docker failure means "cannot run here"
        pytest.skip(f"Docker/Qdrant unavailable: {type(exc).__name__}")
    try:
        yield container
    finally:
        container.stop()


def url_of(container: Any) -> str:
    return f"http://{container.get_container_host_ip()}:{container.exposed_rest_port}"


# --- AT-3: tenant isolation on L1 and L2 -----------------------------------------------------


async def test_at3_tenant_b_never_gets_tenant_a_answers_on_l1_or_l2(at3_stack: Stack) -> None:
    stack = at3_stack
    a, b = await stack.tenant("a"), await stack.tenant("b")
    prompts = random_prompts(20261211, PROMPTS)
    for prompt in prompts:
        assert await stack.ask(a, prompt) == "MISS"
    await stack.wait_for(a, l1=len(prompts), l2=len(prompts))
    calls = len(stack.mock.chat_requests)

    statuses = {await stack.ask(b, prompt) for prompt in prompts}  # L1 miss, then L2 filtered

    assert statuses == {"MISS"}
    assert len(stack.mock.chat_requests) == calls + len(prompts)
    await stack.wait_for(b, l1=len(prompts), l2=len(prompts))
    by_tenant: dict[str, int] = {}
    for payload in await stack.payloads():
        by_tenant[payload["tenant_id"]] = by_tenant.get(payload["tenant_id"], 0) + 1
    assert by_tenant == {a.id: len(prompts), b.id: len(prompts)}
    assert all(k.startswith(f"exact:{b.id}:") for k in await stack.exact_keys(b))

    # Positive control: without its L1 entries, tenant A is served from L2.
    await stack.redis.delete(*await stack.exact_keys(a))
    assert {await stack.ask(a, prompt) for prompt in prompts[:10]} == {"HIT-L2"}
    # ...and tenant B, also without L1, still never from A's points (only its own).
    await stack.redis.delete(*await stack.exact_keys(b))
    calls = len(stack.mock.chat_requests)
    assert {await stack.ask(b, prompt) for prompt in prompts[:10]} == {"HIT-L2"}
    assert len(stack.mock.chat_requests) == calls


async def test_at3_a_flushed_namespace_misses_l2_too(stack: Stack) -> None:
    a = await stack.tenant("a")
    await stack.ask(a, "Which river runs through Paris?")
    await stack.wait_for(a, l1=1, l2=1)

    flushed = await stack.http.post(f"/admin/tenants/{a.id}/cache/flush", headers=ADMIN)
    assert flushed.status_code == 200, flushed.text

    assert await stack.ask(a, "Which river runs through Paris?") == "MISS"


# --- 1-second TTL ----------------------------------------------------------------------------


async def test_entry_with_a_one_second_ttl_is_never_returned_after_it_expires(
    stack: Stack,
) -> None:
    a = await stack.tenant("a", exact_ttl_seconds=1, semantic_ttl_seconds=1)
    prompt = "Which lake is the largest in Peru?"
    await stack.ask(a, prompt)
    await stack.wait_for(a, l1=0, l2=1)

    await asyncio.sleep(1.2)

    assert await stack.exact_keys(a) == []  # Redis expired L1 itself
    assert len(await stack.payloads()) == 1  # the point is still in Qdrant (no TTL there)
    assert await stack.ask(a, prompt) == "MISS"  # ...but the expires_at filter hides it


# --- AT-2: Qdrant paused or stopped ----------------------------------------------------------


async def timed_misses(stack: Stack, tenant: Tenant, prompts: list[str]) -> list[float]:
    samples: list[float] = []
    for prompt in prompts:
        started = time.perf_counter()
        status = await stack.ask(tenant, prompt)
        samples.append((time.perf_counter() - started) * 1000)
        assert status == "MISS"
    return samples


def p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]


async def test_qdrant_stopped_requests_still_succeed_with_small_added_latency(
    engine: AsyncEngine,
    database_url: str,
    redis_url: str,
    own_qdrant: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with running(database_url, redis_url, url_of(own_qdrant)) as stack:
        a = await stack.tenant("a")
        await stack.ask(a, "Which city is the oldest?")
        await stack.wait_for(a, l1=1, l2=1)
        up = await timed_misses(stack, a, random_prompts(1, 40))

        await asyncio.to_thread(own_qdrant.get_wrapped_container().stop)

        assert await stack.ask(a, "Which city is the oldest?") == "HIT-L1"
        down = await timed_misses(stack, a, random_prompts(2, 40))

    added = p95(down) - p95(up)
    with capsys.disabled():
        print(
            f"\nAT-2 Qdrant stopped: MISS p95 up {p95(up):.1f} ms, down {p95(down):.1f} ms, "
            f"added {added:.1f} ms (median up {statistics.median(up):.1f}, "
            f"down {statistics.median(down):.1f})"
        )
    assert added < ADDED_P95_LIMIT_MS


async def test_qdrant_paused_is_a_miss_within_the_budget_and_l2_recovers(
    engine: AsyncEngine,
    database_url: str,
    redis_url: str,
    own_qdrant: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(l2_module, "L2_RETRY_S", RETRY_S)
    prompt = "Why is the river so long?"
    async with running(database_url, redis_url, url_of(own_qdrant)) as stack:
        a = await stack.tenant("a")
        await stack.ask(a, prompt)
        await stack.wait_for(a, l1=1, l2=1)
        await stack.drop_l1(a)
        container = own_qdrant.get_wrapped_container()

        await asyncio.to_thread(container.pause)
        try:
            started = time.perf_counter()
            assert await stack.ask(a, prompt) == "MISS"  # hangs: the 250 ms deadline cuts it
            assert (time.perf_counter() - started) * 1000 < 1000
            await stack.drop_l1(a)  # the miss wrote L1 again
        finally:
            await asyncio.to_thread(container.unpause)

        deadline = time.monotonic() + 20
        while (status := await stack.ask(a, prompt)) != "HIT-L2":
            assert status == "MISS"
            assert time.monotonic() < deadline, "L2 did not come back after unpause"
            await stack.drop_l1(a)
            await asyncio.sleep(RETRY_S)
