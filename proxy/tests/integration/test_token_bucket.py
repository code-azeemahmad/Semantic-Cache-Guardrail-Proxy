"""ratelimit/token_bucket.lua on real Redis 7 (testcontainers): one call takes a bucket token
and reserves budget tokens, or changes nothing; EVALSHA with NOSCRIPT reload. The full
behaviour table: first request, burst, refill, rejection, concurrency, expiration (T2.7)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from redis.asyncio import Redis

from gateway.auth.tenant_state import TenantPolicy
from gateway.ratelimit.degraded import InMemoryRateLimiter
from gateway.ratelimit.gate import RateLimitGate
from gateway.ratelimit.keys import budget_key, rate_key, utc_day
from gateway.ratelimit.limiter import (
    BUDGET_TTL_S,
    Decision,
    LimiterUnavailableError,
    RedisRateLimiter,
)
from gateway.ratelimit.tokens import Reservation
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

    rejected = await take(limiter, now_ms=NOW_MS + 400)  # later: a write would show

    assert (rejected.allowed, rejected.reason, rejected.remaining) == (False, "rate", 0)
    assert rejected.retry_after_ms == 600  # one token at 1 per second, 0.4 refilled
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
        with pytest.raises(LimiterUnavailableError):
            await RedisRateLimiter(dead).load()
    finally:
        await dead.aclose()


# ---------- T2.7 behaviour table ----------

SECOND = 1000


async def drain(limiter: RedisRateLimiter, n: int, **kwargs: object) -> list[Decision]:
    return [await take(limiter, **kwargs) for _ in range(n)]  # type: ignore[arg-type]


async def test_full_bucket_allows_exactly_burst_then_rejects(redis: Redis) -> None:
    policy = POLICY.model_copy(update={"burst": 10, "daily_token_budget": 10**9})
    decisions = await drain(RedisRateLimiter(redis), 11, policy=policy)

    assert [d.allowed for d in decisions] == [True] * 10 + [False]
    assert [d.remaining for d in decisions[:10]] == list(range(9, -1, -1))


async def test_refill_is_linear_in_time_and_floors_remaining(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)  # 60 rpm = 1 token per second, burst 3
    await drain(limiter, 3)

    half = await take(limiter, now_ms=NOW_MS + 500)
    assert (half.allowed, half.retry_after_ms) == (False, 500)  # half a token: wait the rest
    after = await take(limiter, now_ms=NOW_MS + 1500)
    assert (after.allowed, after.remaining) == (True, 0)  # 1.5 tokens → took 1, 0.5 left
    state = await redis.hgetall(rate_key(TENANT))
    assert float(state["tokens"]) == pytest.approx(0.5)


async def test_refill_never_exceeds_capacity(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    await take(limiter)

    later = await take(limiter, now_ms=NOW_MS + 3600 * SECOND)  # an hour idle

    assert later.remaining == 2  # capped at burst 3, minus this request


async def test_rejection_retry_time_reflects_the_missing_fraction(redis: Redis) -> None:
    policy = POLICY.model_copy(update={"rpm": 6})  # one token per 10 s
    limiter = RedisRateLimiter(redis)
    await drain(limiter, 3, policy=policy)

    rejected = await take(limiter, now_ms=NOW_MS + 2500, policy=policy)

    assert (rejected.reason, rejected.retry_after_ms, rejected.retry_after_s) == ("rate", 7500, 8)


async def test_rejections_do_not_delay_refill(redis: Redis) -> None:
    """A client hammering an empty bucket must not push its own refill back."""
    limiter = RedisRateLimiter(redis)
    await drain(limiter, 3)
    for offset in range(100, 1000, 100):
        assert not (await take(limiter, now_ms=NOW_MS + offset)).allowed

    assert (await take(limiter, now_ms=NOW_MS + SECOND)).allowed


@pytest.mark.parametrize("run", range(20))
async def test_50_parallel_requests_with_burst_10_admit_exactly_10(redis: Redis, run: int) -> None:
    policy = POLICY.model_copy(update={"burst": 10, "daily_token_budget": 10**9})
    limiter = RedisRateLimiter(redis)
    tenant = uuid.uuid4()

    decisions = await asyncio.gather(
        *(take(limiter, policy=policy, tenant=tenant) for _ in range(50))
    )

    assert sum(d.allowed for d in decisions) == 10
    assert {d.reason for d in decisions if not d.allowed} == {"rate"}


async def test_parallel_reservations_never_overrun_the_budget(redis: Redis) -> None:
    policy = POLICY.model_copy(update={"burst": 100, "daily_token_budget": 1000})
    limiter = RedisRateLimiter(redis)

    decisions = await asyncio.gather(*(take(limiter, policy=policy, reserve=90) for _ in range(30)))

    assert sum(d.allowed for d in decisions) == 11  # 11 * 90 = 990 <= 1000 < 12 * 90
    assert int(await redis.get(budget()) or 0) == 990
    assert {d.reason for d in decisions if not d.allowed} == {"budget"}


async def test_idle_bucket_expires_and_comes_back_full(redis: Redis) -> None:
    policy = POLICY.model_copy(update={"rpm": 60_000, "burst": 10})  # full in 10 ms
    limiter = RedisRateLimiter(redis)
    await take(limiter, policy=policy)
    assert 0 < await redis.pttl(rate_key(TENANT)) <= 20  # 2x full-refill time

    await asyncio.sleep(0.1)

    assert await redis.exists(rate_key(TENANT)) == 0
    assert (await take(limiter, policy=policy, now_ms=NOW_MS + 100)).remaining == 9


async def test_ttl_is_refreshed_on_every_admitted_request(redis: Redis) -> None:
    policy = POLICY.model_copy(update={"rpm": 1, "burst": 2})  # full refill 120 s → TTL 240 s
    limiter = RedisRateLimiter(redis)
    await take(limiter, policy=policy)
    await redis.pexpire(rate_key(TENANT), 1000)

    await take(limiter, policy=policy)

    assert await redis.pttl(rate_key(TENANT)) > 230 * SECOND


async def test_clock_stepping_back_neither_adds_nor_removes_tokens(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    await drain(limiter, 2)  # 1 token left at NOW

    back = await take(limiter, now_ms=NOW_MS - 60 * SECOND)  # e.g. NTP step

    assert (back.allowed, back.remaining) == (True, 0)  # the stored token is still there
    assert int((await redis.hgetall(rate_key(TENANT)))["ts"]) == NOW_MS  # ts never moves back
    assert not (await take(limiter, now_ms=NOW_MS + 500)).allowed  # no 60 s of free refill
    assert (await take(limiter, now_ms=NOW_MS + SECOND)).allowed


async def test_lowering_burst_caps_stored_tokens_at_once(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    big = POLICY.model_copy(update={"burst": 10})
    await take(limiter, policy=big)  # 9 tokens stored

    small = await take(limiter, policy=POLICY.model_copy(update={"burst": 2}))

    assert small.remaining == 1  # min(capacity 2, 9) - 1


async def test_budget_resets_with_the_utc_day(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    assert (await take(limiter, reserve=1000)).allowed
    assert (await take(limiter, reserve=1, now_ms=NOW_MS + SECOND)).reason == "budget"

    tomorrow = (NOW_MS // 86_400_000 + 1) * 86_400_000
    assert (await take(limiter, reserve=1000, now_ms=tomorrow)).allowed


async def test_zero_reserve_passes_a_spent_budget_but_still_takes_a_token(redis: Redis) -> None:
    """Cost-free calls (e.g. reserve 0) still count against the request rate."""
    limiter = RedisRateLimiter(redis)
    await take(limiter, reserve=1000)

    decision = await take(limiter, reserve=0)

    assert (decision.allowed, decision.remaining) == (True, 1)


# ---------- T2.8 reconciliation ----------


async def test_admitted_decision_carries_its_reservation(redis: Redis) -> None:
    decision = await take(RedisRateLimiter(redis), reserve=250)

    assert decision.reservation == Reservation(
        tenant_id=TENANT, day=utc_day(datetime.fromtimestamp(NOW_MS / 1000, UTC)), tokens=250
    )


async def test_rejected_decision_has_no_reservation(redis: Redis) -> None:
    decision = await take(RedisRateLimiter(redis), reserve=5000)

    assert (decision.allowed, decision.reservation) == (False, None)


async def test_reconcile_refunds_unused_tokens(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    decision = await take(limiter, reserve=800)
    assert decision.reservation is not None

    await limiter.reconcile(decision.reservation, actual=120)

    assert await redis.get(budget()) == "120"
    assert (await take(limiter, reserve=880)).allowed  # the refund is spendable again


async def test_reconcile_charges_usage_above_the_estimate(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    decision = await take(limiter, reserve=100)
    assert decision.reservation is not None

    await limiter.reconcile(decision.reservation, actual=1100)

    assert await redis.get(budget()) == "1100"  # over the limit: next reservation is refused
    assert (await take(limiter, reserve=1)).reason == "budget"


async def test_reconcile_after_midnight_hits_the_reservation_day(redis: Redis) -> None:
    limiter = RedisRateLimiter(redis)
    decision = await take(limiter, reserve=800)
    assert decision.reservation is not None
    tomorrow = (NOW_MS // 86_400_000 + 1) * 86_400_000
    await take(limiter, reserve=10, now_ms=tomorrow)

    await limiter.reconcile(decision.reservation, actual=300)

    assert await redis.get(budget()) == "300"
    next_day = budget_key(TENANT, utc_day(datetime.fromtimestamp(tomorrow / 1000, UTC)))
    assert await redis.get(next_day) == "10"


async def test_reconcile_never_recreates_an_expired_counter(redis: Redis) -> None:
    """INCRBY on a missing key would create a counter with no TTL that never goes away."""
    limiter = RedisRateLimiter(redis)
    decision = await take(limiter, reserve=800)
    assert decision.reservation is not None
    await redis.delete(budget())

    await limiter.reconcile(decision.reservation, actual=100)

    assert await redis.exists(budget()) == 0


async def test_reconcile_with_redis_down_raises_limiter_unavailable() -> None:
    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
    reservation = Reservation(tenant_id=TENANT, day=utc_day(datetime.now(UTC)), tokens=10)
    try:
        with pytest.raises(LimiterUnavailableError):
            await RedisRateLimiter(dead).reconcile(reservation, actual=0)
    finally:
        await dead.aclose()


async def test_parallel_reconciles_keep_the_counter_exact(redis: Redis) -> None:
    policy = POLICY.model_copy(update={"burst": 100, "daily_token_budget": 10**6})
    limiter = RedisRateLimiter(redis)
    decisions = [await take(limiter, policy=policy, reserve=1000) for _ in range(20)]

    await asyncio.gather(
        *(
            limiter.reconcile(d.reservation, actual=i)
            for i, d in enumerate(decisions)
            if d.reservation
        )
    )

    assert await redis.get(budget()) == str(sum(range(20)))


# ---------- T2.9 degraded mode ----------


async def test_gate_degrades_on_a_dead_redis_without_paying_the_timeout_each_time() -> None:
    """Counted, not timed: a wall-clock bound is flaky on a loaded machine."""
    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
    calls = 0

    class Counting(RedisRateLimiter):
        async def acquire(
            self, tenant_id: uuid.UUID, policy: TenantPolicy, *, now_ms: int, reserve: int
        ) -> Decision:
            nonlocal calls
            calls += 1
            return await super().acquire(tenant_id, policy, now_ms=now_ms, reserve=reserve)

    gate = RateLimitGate(Counting(dead), InMemoryRateLimiter())
    roomy = POLICY.model_copy(update={"burst": 10})  # degraded capacity 5
    try:
        first = await gate.admit(TENANT, roomy, now_ms=NOW_MS, reserve=100)
        second = await gate.admit(TENANT, roomy, now_ms=NOW_MS + 100, reserve=100)
    finally:
        await dead.aclose()

    assert gate.degraded and first.reservation is None and second.allowed
    assert calls == 1  # the second call stayed in memory until the next probe


async def test_gate_uses_redis_when_it_is_up(redis: Redis) -> None:
    gate = RateLimitGate(RedisRateLimiter(redis), InMemoryRateLimiter())
    decision = await gate.admit(TENANT, POLICY, now_ms=NOW_MS, reserve=100)

    await gate.settle(decision, actual=40)

    assert not gate.degraded and await redis.get(budget()) == "40"
