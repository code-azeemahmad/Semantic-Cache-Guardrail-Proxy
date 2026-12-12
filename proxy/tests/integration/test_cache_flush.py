"""T4.5 `POST /admin/tenants/{id}/cache/flush` through HTTP and the real lifespan on Postgres 16
+ Redis 7: the flush increments `cache_ns` and overwrites `tenant:{id}` in the same call, so
answers cached before it stop being served on the next request (not after the 300 s tenant
cache TTL). The model is a fake (no Ollama needed)."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.api import admin
from gateway.auth.tenant_state import TenantState
from gateway.config import Settings
from gateway.main import create_app
from gateway.providers.base import ChatResult, Usage
from tests.fakes.auth import TEST_ADMIN_TOKEN, TEST_PEPPER
from tests.unit.api.fake_provider import FakeProvider

pytestmark = pytest.mark.integration

ADMIN = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
CHAT = {
    "model": "default",
    "messages": [{"role": "user", "content": "What is the capital of France?"}],
    "max_tokens": 8,
    "temperature": 0,
}


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider(result=ChatResult("up", "m", "Paris.", "stop", Usage(9, 2)))


@pytest.fixture
async def app(
    engine: AsyncEngine, database_url: str, redis_url: str, provider: FakeProvider
) -> AsyncIterator[FastAPI]:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url=database_url,
        redis_url=redis_url,
        api_key_pepper=TEST_PEPPER,
        admin_token=TEST_ADMIN_TOKEN,
    )
    application = create_app(settings, provider=provider)
    async with application.router.lifespan_context(application):
        await application.state.redis.flushdb()
        yield application


@pytest.fixture
async def http(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw"
    ) as client:
        yield client


async def tenant_with_key(http: httpx.AsyncClient, name: str) -> tuple[str, dict[str, str]]:
    tenant = (await http.post("/admin/tenants", json={"name": name}, headers=ADMIN)).json()
    key = await http.post(f"/admin/tenants/{tenant['id']}/keys", json={"name": "ci"}, headers=ADMIN)
    return tenant["id"], {"Authorization": f"Bearer {key.json()['key']}"}


async def x_cache(http: httpx.AsyncClient, auth: dict[str, str]) -> str:
    response = await http.post("/v1/chat/completions", json=CHAT, headers=auth)
    assert response.status_code == 200, response.text
    return response.headers["x-cache"]


async def flush(http: httpx.AsyncClient, tenant_id: str) -> httpx.Response:
    return await http.post(f"/admin/tenants/{tenant_id}/cache/flush", headers=ADMIN)


async def cached_state(app: FastAPI, tenant_id: str) -> dict[str, Any]:
    raw = await app.state.redis.get(f"tenant:{tenant_id}")
    assert raw is not None
    state: dict[str, Any] = json.loads(raw)["value"]  # inside the stamped envelope
    return state


async def test_flush_stops_cached_answers_on_the_next_request(
    app: FastAPI, engine: AsyncEngine, http: httpx.AsyncClient, provider: FakeProvider
) -> None:
    """The reviewer's case: `tenant:{id}` still held the old `cache_ns`, so without the
    overwrite the old answers would keep being served for up to 300 s."""
    a, auth_a = await tenant_with_key(http, "a")
    b, auth_b = await tenant_with_key(http, "b")
    for auth in (auth_a, auth_b):
        assert [await x_cache(http, auth) for _ in range(2)] == ["MISS", "HIT-L1"]
    calls_before = len(provider.calls)

    flushed = await flush(http, a)

    assert flushed.status_code == 200
    assert flushed.headers["cache-control"] == "no-store"
    assert (flushed.json()["id"], flushed.json()["cache_ns"]) == (a, 2)
    assert [await x_cache(http, auth_a) for _ in range(2)] == ["MISS", "HIT-L1"]
    assert await x_cache(http, auth_b) == "HIT-L1"  # B's cache untouched
    assert len(provider.calls) == calls_before + 1  # only A's first request reached the model
    assert (await cached_state(app, b))["cache_ns"] == 1  # B's namespace unchanged
    async with engine.connect() as conn:
        stored_b = await conn.scalar(text("SELECT cache_ns FROM tenants WHERE id = :id"), {"id": b})
    assert stored_b == 1


async def test_flush_overwrites_the_tenant_cache_entry_at_once(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    tenant_id, auth = await tenant_with_key(http, "acme")
    await x_cache(http, auth)  # tenant:{id} now cached with cache_ns 1
    before = await cached_state(app, tenant_id)
    assert before["cache_ns"] == 1

    await flush(http, tenant_id)

    after = await cached_state(app, tenant_id)
    assert after == {**before, "cache_ns": 2}  # status and policy unchanged
    assert 3595 <= await app.state.redis.ttl(f"tenant:{tenant_id}") <= 3600  # ADR-017


async def test_flush_only_ever_increments(engine: AsyncEngine, http: httpx.AsyncClient) -> None:
    tenant_id, _ = await tenant_with_key(http, "acme")

    namespaces = [(await flush(http, tenant_id)).json()["cache_ns"] for _ in range(3)]

    assert namespaces == [2, 3, 4]
    async with engine.connect() as conn:
        stored = await conn.scalar(
            text("SELECT cache_ns FROM tenants WHERE id = :id"), {"id": tenant_id}
        )
    assert stored == 4


async def test_concurrent_flushes_leave_the_newest_namespace_cached(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    """Writes are serialized under the tenant-state lock: a slower refresh can never put an
    older `cache_ns` over a newer one (which would bring back flushed answers)."""
    tenant_id, _ = await tenant_with_key(http, "acme")

    responses = await asyncio.gather(*(flush(http, tenant_id) for _ in range(5)))

    assert sorted(r.json()["cache_ns"] for r in responses) == [2, 3, 4, 5, 6]
    assert (await cached_state(app, tenant_id))["cache_ns"] == 6


async def test_a_delayed_refresh_cannot_put_an_older_namespace_back(
    app: FastAPI, http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic race: the first flush re-reads `cache_ns` 2 and stalls; a second flush
    commits 3. Without the tenant-state lock the second would write 3 first and the stalled
    one would then write 2 over it, bringing back answers flushed by the second."""
    tenant_id, _ = await tenant_with_key(http, "acme")
    first_read = asyncio.Event()
    release = asyncio.Event()

    class StallFirstRead(admin.PostgresTenantDirectory):
        async def find(self, key: str) -> TenantState | None:
            state = await super().find(key)
            if not first_read.is_set():
                first_read.set()
                await release.wait()
            return state

    monkeypatch.setattr(admin, "PostgresTenantDirectory", StallFirstRead)

    async def second_flush() -> httpx.Response:
        await first_read.wait()
        pending = asyncio.ensure_future(flush(http, tenant_id))
        await asyncio.sleep(0.2)  # let it run as far as it can before the first resumes
        release.set()
        return await pending

    first, second = await asyncio.gather(flush(http, tenant_id), second_flush())

    assert (first.json()["cache_ns"], second.json()["cache_ns"]) == (2, 3)
    assert (await cached_state(app, tenant_id))["cache_ns"] == 3


async def test_flush_of_an_unknown_tenant_is_404(http: httpx.AsyncClient) -> None:
    response = await flush(http, str(uuid.uuid4()))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_flush_with_redis_down_is_503_and_retry_succeeds(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    tenant_id, auth = await tenant_with_key(http, "acme")
    assert [await x_cache(http, auth) for _ in range(2)] == ["MISS", "HIT-L1"]
    real = app.state.redis
    app.state.redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
    try:
        failed = await flush(http, tenant_id)
    finally:
        await app.state.redis.aclose()
        app.state.redis = real

    assert failed.status_code == 503 and int(failed.headers["retry-after"]) > 0
    message = failed.json()["error"]["message"]
    assert "cached answers" in message and "300 seconds" in message
    retried = await flush(http, tenant_id)
    assert retried.status_code == 200
    assert retried.json()["cache_ns"] == 3  # a retry is one more flush: harmless
    assert (await cached_state(app, tenant_id))["cache_ns"] == 3
    assert await x_cache(http, auth) == "MISS"
