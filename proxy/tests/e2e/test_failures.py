"""T9.1: failure drills with real Ollama (AT-1, AT-2, AT-10; FM-1, FM-2, FM-4, FM-14).

The gateway runs with its real lifespan (`running()` from the integration suite) on throwaway
containers, so the dev stores and `.env` are never touched. Redis and Qdrant get a fixed host
port: Docker would otherwise pick a new one on restart and the gateway could not reconnect.

`L2_TIMEOUT_MS` is raised: at the 250 ms default about a quarter of L2 lookups time out on the
CPU dev laptop (FM-9), and with memory full a model idle for a while is paged out, so the first
embed after generation can take ~3 s. A timed-out lookup stores no vector, so the cache is seeded
until both layers hold the entry, and recovery is given time for the same. `TTFT_TIMEOUT_S` is
raised too: on a throttled host the primary can pass 20 s, the answer then comes from the
fallback and is never cached, and these drills are about the stores. `GUARD_TIMEOUT_MS` too: the
PII scan of an answer competes with generation for the CPU, and a scan past the limit skips the
cache write (FM-10), so the first answer the drill relies on might never be stored. AT-2's
added-latency
bound is asserted against the mock (test_phase5_isolation.py); here real generation varies by
seconds, so latency is only printed.

Needs Docker and Ollama (EXIT_OLLAMA_URL) with PRIMARY_MODEL, FALLBACK_MODEL and EMBED_MODEL;
skipped otherwise. The AT-1 drill adds a model alias in Ollama and removes it afterwards.
"""

import asyncio
import os
import socket
import statistics
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.config import Settings
from gateway.providers.breaker import BreakerState
from tests.integration.conftest import QDRANT_IMAGE, REDIS_IMAGE
from tests.integration.test_phase5_isolation import Stack, Tenant, chat, running

pytestmark = [pytest.mark.e2e, pytest.mark.filterwarnings("ignore::DeprecationWarning")]

OLLAMA_URL = os.environ.get("EXIT_OLLAMA_URL", "http://localhost:11434")
DEFAULTS = Settings(_env_file=None)  # type: ignore[call-arg]
ALIAS = "e2e-t91-primary:latest"  # AT-1: a PRIMARY_MODEL that does not exist until copied
WARMUP_TIMEOUT_S = 300.0  # a cold load on CPU takes 20-75 s (FM-16)
L2_TIMEOUT_MS = 5000
TTFT_TIMEOUT_S = 90.0
GUARD_TIMEOUT_MS = 2000
COOLDOWN_S = 5.0
RECOVERY_DEADLINE_S = 180.0  # L2_RETRY_S is 30 s, the Redis probe 5 s; plus cold model calls
SEED_ATTEMPTS = 3
OPENS_WITHIN = 20  # AT-1
DEGRADED_ADMITTED = 5  # half of burst=10
BLOCKED = "drill-blocked"
CACHED = "Answer in one word: what is the capital of France?"
# Unrelated topics, so none is an L2 near-match of another.
FRESH = (
    "Answer in one word: what colour is a ripe banana?",
    "Answer in one word: how many legs has a spider?",
    "Answer in one word: which planet is called the red planet?",
    "Answer in one word: what do bees make?",
    "Answer in one word: what is frozen water called?",
    "Answer in one word: which animal says moo?",
)


def _tagged(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


def _installed() -> set[str]:
    tags = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=5).raise_for_status().json()
    return {m["name"] for m in tags.get("models", [])}


def _warm(model: str) -> None:
    """Load a model directly: a cold load through the gateway is cancelled (FM-16)."""
    embed = model == DEFAULTS.embed_model
    body: dict[str, Any] = {"model": model}
    body |= (
        {"input": "warm up"}
        if embed
        else {"prompt": "hi", "stream": False, "options": {"num_predict": 1}}
    )
    path = "/api/embed" if embed else "/api/generate"
    httpx.post(f"{OLLAMA_URL}{path}", json=body, timeout=WARMUP_TIMEOUT_S).raise_for_status()


def _copy_model(source: str, destination: str) -> None:
    body = {"source": source, "destination": destination}
    httpx.post(f"{OLLAMA_URL}/api/copy", json=body, timeout=30).raise_for_status()


def _delete_model(name: str) -> None:
    httpx.request("DELETE", f"{OLLAMA_URL}/api/delete", json={"model": name}, timeout=30)


def _unload(model: str) -> None:
    """Free a model's memory. Ollama loads an alias as a separate model, so the primary and
    its alias side by side would not fit beside the other models on the dev laptop."""
    body = {"model": model, "keep_alive": 0}
    httpx.post(f"{OLLAMA_URL}/api/generate", json=body, timeout=60).raise_for_status()


@pytest.fixture(scope="module")
def ollama() -> None:
    models = (DEFAULTS.primary_model, DEFAULTS.fallback_model, DEFAULTS.embed_model)
    try:
        installed = _installed()
    except (httpx.HTTPError, ValueError):
        pytest.skip(f"no Ollama at {OLLAMA_URL}")
    if missing := [m for m in models if _tagged(m) not in installed]:
        pytest.skip(f"models not pulled: {missing}")
    for model in models:
        _warm(model)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _store(kind: str) -> Iterator[tuple[Any, str]]:
    """(docker container, URL) of a throwaway store on a port that survives a restart."""
    port = _free_port()
    try:
        if kind == "redis":
            from testcontainers.community.redis import RedisContainer

            container = RedisContainer(REDIS_IMAGE).with_bind_ports(6379, port)
            url = f"redis://127.0.0.1:{port}/0"
        else:
            from testcontainers.community.qdrant import QdrantContainer

            container = QdrantContainer(QDRANT_IMAGE).with_bind_ports(6333, port)
            url = f"http://127.0.0.1:{port}"
        container.start()
    except Exception as exc:  # noqa: BLE001 - any Docker failure means "cannot run here"
        pytest.skip(f"Docker/{kind} unavailable: {type(exc).__name__}")
    try:
        yield container.get_wrapped_container(), url
    finally:
        container.stop()


@pytest.fixture
def redis_store() -> Iterator[tuple[Any, str]]:
    yield from _store("redis")


@pytest.fixture
def qdrant_store() -> Iterator[tuple[Any, str]]:
    yield from _store("qdrant")


async def post(stack: Stack, tenant: Tenant, content: str, **extra: Any) -> httpx.Response:
    return await stack.http.post(
        "/v1/chat/completions",
        json=chat(content, **{"max_tokens": 48, **extra}),
        headers=tenant.auth,
        timeout=120,
    )


async def timed(stack: Stack, tenant: Tenant, content: str) -> tuple[httpx.Response, float]:
    started = time.perf_counter()
    response = await post(stack, tenant, content)
    assert response.status_code == 200, response.text
    return response, (time.perf_counter() - started) * 1000


async def seed(stack: Stack, tenant: Tenant, content: str) -> httpx.Response:
    """Ask until the answer is in L1 and L2. A miss whose L2 lookup timed out stores no vector
    (FM-9), so the L1 entry is removed and the prompt asked again, up to SEED_ATTEMPTS times."""
    for _ in range(SEED_ATTEMPTS - 1):
        response, _ = await timed(stack, tenant, content)
        try:
            await stack.wait_for(tenant, l1=1, l2=1)
        except AssertionError:
            if keys := await stack.exact_keys(tenant):
                await stack.redis.delete(*keys)
            continue
        return response
    response, _ = await timed(stack, tenant, content)
    await stack.wait_for(tenant, l1=1, l2=1)
    return response


async def dependency(stack: Stack, name: str) -> str:
    body = (await stack.http.get("/readyz")).json()
    return str(body["dependencies"][name])


async def seconds_until(recovered: Callable[[], Awaitable[bool]]) -> float:
    started = time.monotonic()
    while not await recovered():
        assert time.monotonic() - started < RECOVERY_DEADLINE_S, "no recovery without a restart"
        await asyncio.sleep(1)
    return time.monotonic() - started


def report(capsys: pytest.CaptureFixture[str], line: str) -> None:
    with capsys.disabled():
        print(f"\n{line}")  # noqa: T201 - drill numbers are recorded in progress.md


# --- AT-2 / FM-1: Qdrant stopped and started -------------------------------------------------


async def test_qdrant_stop_and_start(
    ollama: None,
    engine: AsyncEngine,
    database_url: str,
    redis_store: tuple[Any, str],
    qdrant_store: tuple[Any, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    qdrant, qdrant_url = qdrant_store
    async with running(
        database_url,
        redis_store[1],
        qdrant_url,
        ollama_base_url=OLLAMA_URL,
        l2_timeout_ms=L2_TIMEOUT_MS,
        ttft_timeout_s=TTFT_TIMEOUT_S,
        guard_timeout_ms=GUARD_TIMEOUT_MS,
    ) as stack:
        tenant = await stack.tenant("drill-qdrant")
        await seed(stack, tenant, CACHED)
        up = [(await timed(stack, tenant, prompt))[1] for prompt in FRESH[:3]]

        await asyncio.to_thread(qdrant.stop)

        assert (await post(stack, tenant, CACHED)).headers["x-cache"] == "HIT-L1"
        down: list[float] = []
        for prompt in FRESH[3:]:
            response, elapsed = await timed(stack, tenant, prompt)
            assert response.headers["x-cache"] == "MISS"
            down.append(elapsed)
        assert await dependency(stack, "qdrant") == "degraded"

        await asyncio.to_thread(qdrant.start)

        async def l2_is_back() -> bool:
            await stack.drop_l1(tenant)
            response = await post(stack, tenant, CACHED)
            assert response.status_code == 200, response.text
            return response.headers["x-cache"] == "HIT-L2"

        recovery_s = await seconds_until(l2_is_back)
        assert await dependency(stack, "qdrant") == "ok"

    report(
        capsys,
        f"AT-2 Qdrant: MISS median up {statistics.median(up):.0f} ms, "
        f"down {statistics.median(down):.0f} ms; L2 back {recovery_s:.0f} s after start",
    )


# --- AT-10 / FM-2: Redis stopped and started -------------------------------------------------


async def test_redis_stop_and_start(
    ollama: None,
    engine: AsyncEngine,
    database_url: str,
    redis_store: tuple[Any, str],
    qdrant_store: tuple[Any, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    redis, redis_url = redis_store
    async with running(
        database_url,
        redis_url,
        qdrant_store[1],
        ollama_base_url=OLLAMA_URL,
        l2_timeout_ms=L2_TIMEOUT_MS,
        ttft_timeout_s=TTFT_TIMEOUT_S,
        guard_timeout_ms=GUARD_TIMEOUT_MS,
    ) as stack:
        tenant = await stack.tenant("drill-redis")
        limited = await stack.tenant(
            "drill-redis-limits", rpm=6, burst=10, banned_patterns=[BLOCKED]
        )
        await seed(stack, tenant, CACHED)
        assert (await post(stack, tenant, CACHED)).headers["x-cache"] == "HIT-L1"

        await asyncio.to_thread(redis.stop)

        # The key is checked against Postgres; L1 is skipped, L2 may still answer.
        known, _ = await timed(stack, tenant, CACHED)
        assert known.headers["x-cache"] in {"MISS", "HIT-L2"}
        for prompt in FRESH[:2]:
            response, _ = await timed(stack, tenant, prompt)
            assert response.headers["x-cache"] == "MISS"
        assert await dependency(stack, "redis") == "degraded"

        # The rate limit (step 4) runs before the guardrails: an admitted request is refused by
        # the banned pattern (403) without calling the model, so no token refills meanwhile.
        answers = [await post(stack, limited, BLOCKED) for _ in range(DEGRADED_ADMITTED + 2)]
        assert [a.status_code for a in answers] == [403] * DEGRADED_ADMITTED + [429] * 2
        for rejected in answers[DEGRADED_ADMITTED:]:
            assert rejected.json()["error"]["code"] == "rate_limited"
            assert int(rejected.headers["retry-after"]) >= 1

        await asyncio.to_thread(redis.start)

        async def l1_is_back() -> bool:
            response = await post(stack, tenant, CACHED)
            assert response.status_code == 200, response.text
            return response.headers["x-cache"] == "HIT-L1"

        recovery_s = await seconds_until(l1_is_back)
        assert await dependency(stack, "redis") == "ok"

    report(capsys, f"AT-10 Redis: HIT-L1 and limits back {recovery_s:.0f} s after start")


# --- AT-1 / FM-4: invalid primary, then recovery ---------------------------------------------


async def test_invalid_primary_falls_back_opens_the_breaker_and_recovers(
    ollama: None,
    engine: AsyncEngine,
    database_url: str,
    redis_store: tuple[Any, str],
    qdrant_store: tuple[Any, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    if ALIAS in _installed():
        pytest.skip(f"{ALIAS} already exists in Ollama; not overwriting it")
    fallback = DEFAULTS.fallback_model
    async with running(
        database_url,
        redis_store[1],
        qdrant_store[1],
        ollama_base_url=OLLAMA_URL,
        primary_model=ALIAS,
        breaker_cooldown_s=COOLDOWN_S,
        ttft_timeout_s=TTFT_TIMEOUT_S,
    ) as stack:
        tenant = await stack.tenant("drill-primary", pii_mode="off")

        async def ask(content: str) -> str:
            response = await post(stack, tenant, content, cache="bypass", max_tokens=4)
            assert response.status_code == 200, response.text
            return response.headers["x-model-used"]

        calls = 0
        while calls == 0 or stack.app.state.router.state(ALIAS) is not BreakerState.OPEN:
            calls += 1
            assert calls <= OPENS_WITHIN, "breaker did not open"
            assert await ask(f"Say {calls}.") == fallback

        try:
            await asyncio.to_thread(_unload, DEFAULTS.primary_model)
            await asyncio.to_thread(_copy_model, DEFAULTS.primary_model, ALIAS)
            await asyncio.to_thread(_warm, ALIAS)
            await asyncio.sleep(COOLDOWN_S)

            recovered = [await ask(f"Count {i}.") for i in range(3)]

            assert recovered == [ALIAS] * 3  # 2 probes close the breaker
            assert stack.app.state.router.state(ALIAS) is BreakerState.CLOSED
        finally:
            await asyncio.to_thread(_delete_model, ALIAS)
            await asyncio.to_thread(_warm, DEFAULTS.primary_model)  # for the drills after this

    report(capsys, f"AT-1: breaker opened after {calls} requests; primary back after cooldown")


# --- FM-14: Ollama unreachable ---------------------------------------------------------------


async def test_ollama_down_serves_cache_hits_and_503s_the_rest(
    ollama: None,
    engine: AsyncEngine,
    database_url: str,
    redis_store: tuple[Any, str],
    qdrant_store: tuple[Any, str],
) -> None:
    async with running(
        database_url,
        redis_store[1],
        qdrant_store[1],
        ollama_base_url=OLLAMA_URL,
        l2_timeout_ms=L2_TIMEOUT_MS,
        ttft_timeout_s=TTFT_TIMEOUT_S,
        guard_timeout_ms=GUARD_TIMEOUT_MS,
    ) as stack:
        tenant = await stack.tenant("drill-ollama")
        first = await seed(stack, tenant, CACHED)

        # Point the gateway at a closed port; the host's Ollama is left running.
        stack.app.state.http_client.base_url = f"http://127.0.0.1:{_free_port()}"

        hit, _ = await timed(stack, tenant, CACHED)
        refused = await post(stack, tenant, FRESH[0])

        assert hit.headers["x-cache"] == "HIT-L1"
        assert hit.json()["choices"][0]["message"] == first.json()["choices"][0]["message"]
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "upstream_unavailable"
        assert int(refused.headers["retry-after"]) >= 1
