"""Phase 2 exit (T2.10, AT-8) through HTTP and the real lifespan on Postgres 16 + Redis 7:
50 parallel requests with burst 10 → exactly 10 succeed, every run; budgets settle with real
usage; revocation and suspension are immediate. The model is a fake (no Ollama needed)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.config import Settings
from gateway.main import create_app
from gateway.providers.base import ChatResult, Usage
from gateway.ratelimit.keys import budget_key, utc_day
from tests.fakes.auth import TEST_ADMIN_TOKEN, TEST_PEPPER
from tests.unit.api.fake_provider import FakeProvider

pytestmark = pytest.mark.integration

ADMIN = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
RUNS = 20
PARALLEL = 50
BURST = 10
POLICY: dict[str, Any] = {
    "rpm": 1,  # one token a minute: nothing refills during a run
    "burst": BURST,
    "daily_token_budget": 10**6,
    "max_prompt_tokens": 3000,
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
CHAT = {"model": "default", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 8}


@pytest.fixture
async def app(engine: AsyncEngine, database_url: str, redis_url: str) -> AsyncIterator[FastAPI]:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url=database_url,
        redis_url=redis_url,
        api_key_pepper=TEST_PEPPER,
        admin_token=TEST_ADMIN_TOKEN,
        # AT-8 measures the rate limiter: its 10 admitted requests all reach the one PII
        # thread at once, more than the default queue of 8 (which would shed 2 as 503
        # overloaded, ADR-010). Guard latency under load is measured in T3.8 instead.
        pii_queue_max=16,
    )
    provider = FakeProvider(result=ChatResult("up", "m", "pong", "stop", Usage(9, 2)))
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


async def tenant_with_key(
    http: httpx.AsyncClient, name: str, policy: dict[str, Any] = POLICY
) -> tuple[str, str, dict[str, str]]:
    """(tenant id, key id, client auth header) for a new tenant with `policy`."""
    tenant = (await http.post("/admin/tenants", json={"name": name}, headers=ADMIN)).json()
    put = await http.put(f"/admin/tenants/{tenant['id']}/policy", json=policy, headers=ADMIN)
    assert put.status_code == 200, put.text
    key = await http.post(f"/admin/tenants/{tenant['id']}/keys", json={"name": "ci"}, headers=ADMIN)
    created = key.json()
    return tenant["id"], created["id"], {"Authorization": f"Bearer {created['key']}"}


async def test_50_parallel_requests_with_burst_10_admit_exactly_10_every_run(
    http: httpx.AsyncClient,
) -> None:
    outcomes: list[tuple[int, int]] = []
    for run in range(RUNS):
        _, _, auth = await tenant_with_key(http, f"burst-{run}")
        responses = await asyncio.gather(
            *(http.post("/v1/chat/completions", json=CHAT, headers=auth) for _ in range(PARALLEL))
        )
        codes = [r.status_code for r in responses]
        outcomes.append((codes.count(200), codes.count(429)))
        for rejected in (r for r in responses if r.status_code == 429):
            assert rejected.json()["error"]["code"] == "rate_limited"
            assert int(rejected.headers["retry-after"]) >= 1

    assert outcomes == [(BURST, PARALLEL - BURST)] * RUNS


async def test_success_reports_remaining_and_budget_settles_with_real_usage(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    tenant_id, _, auth = await tenant_with_key(http, "usage")
    remaining = []
    for _ in range(3):
        response = await http.post("/v1/chat/completions", json=CHAT, headers=auth)
        remaining.append(int(response.headers["x-ratelimit-remaining"]))

    assert remaining == [9, 8, 7]
    day = utc_day(datetime.now(UTC))
    counter = await app.state.redis.get(budget_key(uuid.UUID(tenant_id), day))
    assert int(counter) == 3 * 11  # reported usage (9 + 2), not the reservation (1 + 8)
    listed = (await http.get("/admin/tenants", headers=ADMIN)).json()["data"]
    assert [t["tokens_today"] for t in listed if t["id"] == tenant_id] == [33]


async def test_budget_exhaustion_is_429_budget_exceeded(http: httpx.AsyncClient) -> None:
    _, _, auth = await tenant_with_key(http, "small", {**POLICY, "daily_token_budget": 19})
    first = await http.post("/v1/chat/completions", json=CHAT, headers=auth)  # 11 used
    # 11 used, next reserve 9: 20 > 19 (exactly 20 would be at the limit: allowed)
    second = await http.post("/v1/chat/completions", json=CHAT, headers=auth)

    assert first.status_code == 200
    assert second.status_code == 429 and second.json()["error"]["code"] == "budget_exceeded"
    assert int(second.headers["retry-after"]) >= 1


async def test_revocation_and_suspension_are_immediate(http: httpx.AsyncClient) -> None:
    _, key_id, auth = await tenant_with_key(http, "revoke")
    other_id, _, other = await tenant_with_key(http, "suspend")
    for headers in (auth, other):  # both now cached in Redis (apikey: and tenant:)
        ok = await http.post("/v1/chat/completions", json=CHAT, headers=headers)
        assert ok.status_code == 200

    await http.delete(f"/admin/keys/{key_id}", headers=ADMIN)
    await http.patch(f"/admin/tenants/{other_id}", json={"status": "suspended"}, headers=ADMIN)

    revoked = await http.post("/v1/chat/completions", json=CHAT, headers=auth)
    suspended = await http.post("/v1/chat/completions", json=CHAT, headers=other)
    assert (revoked.status_code, revoked.json()["error"]["code"]) == (401, "invalid_api_key")
    assert (suspended.status_code, suspended.json()["error"]["code"]) == (403, "tenant_suspended")
