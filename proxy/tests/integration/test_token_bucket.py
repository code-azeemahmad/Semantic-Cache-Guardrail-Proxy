"""ratelimit/token_bucket.lua on real Redis 7 (testcontainers): one call takes a bucket token
and reserves budget tokens, or changes nothing; EVALSHA with NOSCRIPT reload. The full
behaviour table (refill, concurrency, expiry) is T2.7."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from redis.asyncio import Redis

from gateway.auth.tenant_state import TenantPolicy
from gateway.ratelimit.keys import budget_key, rate_key, utc_day
from gateway.ratelimit.limiter import (
    BUDGET_TTL_S,
    Decision,
    LimiterUnavailableError,
    RedisRateLimiter,
)
from tests.fakes.auth import DEFAULT_POLICY

pytestmark = pytest.mark.integration

NOW_MS = 1_765_000_000_000  # 2025-12-06T05:46:40Z
TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
OTHER = uuid.UUID("00000000-0000-4000-8000-0000000000b2")
POLICY = DEFAULT_POLICY.model_copy(update={"rpm": 60, "burst": 3, "daily_token_budget": 1000})


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url, decode_responses=True)
    await client.flushdb()
    try:
        yield client
    finally:
        await client.aclose()


def budget(tenant: uuid.UUID = TENANT) -> str:
    return budget_key(tenant, utc_day(datetime.fromtimestamp(NOW_MS / 1000, UTC)))


async def take(
    limiter: RedisRateLimiter,
    *,
    reserve: int = 100,
    now_ms: int = NOW_MS,
    tenant: uuid.UUID = TENANT,
    policy: TenantPolicy = POLICY,
) -> Decision:
    return await limiter.acquire(tenant, policy, now_ms=now_ms, reserve=reserve)


async def test_first_request_takes_one_token_and_reserves_the_budget(redis: Redis) -> None:
    decision = await take(RedisRateLimiter(redis), reserve=250)

    assert (decision.allowed, decision.remaining, decision.reason) == (True, 2, "ok")
    state = await redis.hgetall(rate_key(TENANT))
    assert float(state["tokens"]) == 2 and int(state["ts"]) == NOW_MS
    assert 0 < await redis.pttl(rate_key(TENANT)) <= 2 * 3000  # 2x time to refill 3 at 1/s
    assert await redis.get(budget()) == "250"
    assert BUDGET_TTL_S - 5 <= await redis.ttl(budget()) <= BUDGET_TTL_S


async def test_empty_bucket_is_rate_limited_without_changing_state(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    for _ in range(3):
        assert (await take(limiter)).allowed
    before = (await redis.hgetall(rate_key(TENANT)), await redis.get(budget()))

    rejected = await take(limiter)

    assert (rejected.allowed, rejected.reason, rejected.remaining) == (False, "rate", 0)
    assert rejected.retry_after_ms == 1000  # one token at 1 per second
    assert (await redis.hgetall(rate_key(TENANT)), await redis.get(budget())) == before


async def test_budget_overrun_is_rejected_without_taking_a_bucket_token(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    assert (await take(limiter, reserve=900)).allowed
    before = (await redis.hgetall(rate_key(TENANT)), await redis.get(budget()))

    rejected = await take(limiter, reserve=101)

    assert (rejected.allowed, rejected.reason, rejected.remaining) == (False, "budget", 2)
    midnight_ms = (NOW_MS // 86_400_000 + 1) * 86_400_000
    assert rejected.retry_after_ms == midnight_ms - NOW_MS  # until the UTC day resets
    assert (await redis.hgetall(rate_key(TENANT)), await redis.get(budget())) == before
    assert (await take(limiter, reserve=100)).allowed  # exactly at the limit is allowed


async def test_tenants_have_separate_buckets_and_budgets(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    for _ in range(3):
        await take(limiter)

    assert not (await take(limiter)).allowed
    assert (await take(limiter, tenant=OTHER)).remaining == 2
    assert await redis.get(budget(OTHER)) == "100"


async def test_script_reloads_after_noscript(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    await limiter.load()
    await redis.script_flush()  # e.g. Redis restarted without persistence

    assert (await take(limiter)).allowed


async def test_redis_down_raises_limiter_unavailable() -> None:
    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
    try:
        with pytest.raises(LimiterUnavailableError):
            await take(RedisRateLimiter(dead))
    finally:
        await dead.aclose()
