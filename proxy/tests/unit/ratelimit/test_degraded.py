"""In-memory limiter used while Redis is down (ADR-006): half the policy's burst and rate,
no budgets, bounded memory. Same bucket rules as token_bucket.lua."""

import uuid

from gateway.ratelimit.degraded import MAX_TRACKED_TENANTS, InMemoryRateLimiter, degraded_limits
from tests.fakes.auth import DEFAULT_POLICY

NOW = 1_765_000_000_000
TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
POLICY = DEFAULT_POLICY.model_copy(update={"rpm": 60, "burst": 10})


def test_degraded_limits_are_half_the_policy_and_at_least_one() -> None:
    assert degraded_limits(POLICY) == (5, 30)
    assert degraded_limits(POLICY.model_copy(update={"rpm": 1, "burst": 1})) == (1, 1)


def test_full_bucket_admits_half_the_burst() -> None:
    limiter = InMemoryRateLimiter()
    decisions = [limiter.acquire(TENANT, POLICY, now_ms=NOW, reserve=10**9) for _ in range(6)]

    assert [d.allowed for d in decisions] == [True] * 5 + [False]
    assert decisions[-1].reason == "rate" and decisions[-1].retry_after_ms == 2000  # 30 rpm


def test_budgets_are_not_enforced_and_nothing_is_reserved() -> None:
    policy = POLICY.model_copy(update={"daily_token_budget": 1})
    decision = InMemoryRateLimiter().acquire(TENANT, policy, now_ms=NOW, reserve=10**9)

    assert decision.allowed and decision.reservation is None


def test_refill_capped_and_clock_steps_back_add_nothing() -> None:
    limiter = InMemoryRateLimiter()
    for _ in range(5):
        limiter.acquire(TENANT, POLICY, now_ms=NOW, reserve=0)

    assert not limiter.acquire(TENANT, POLICY, now_ms=NOW - 60_000, reserve=0).allowed
    assert limiter.acquire(TENANT, POLICY, now_ms=NOW + 2000, reserve=0).allowed
    assert limiter.acquire(TENANT, POLICY, now_ms=NOW + 3_600_000, reserve=0).remaining == 4


def test_rejections_change_nothing() -> None:
    limiter = InMemoryRateLimiter()
    for _ in range(5):
        limiter.acquire(TENANT, POLICY, now_ms=NOW, reserve=0)
    for offset in range(100, 2000, 100):
        assert not limiter.acquire(TENANT, POLICY, now_ms=NOW + offset, reserve=0).allowed

    assert limiter.acquire(TENANT, POLICY, now_ms=NOW + 2000, reserve=0).allowed


def test_tenants_have_separate_buckets() -> None:
    limiter = InMemoryRateLimiter()
    for _ in range(5):
        limiter.acquire(TENANT, POLICY, now_ms=NOW, reserve=0)

    assert limiter.acquire(uuid.uuid4(), POLICY, now_ms=NOW, reserve=0).remaining == 4


def test_memory_is_bounded_by_evicting_the_least_recently_used_tenant() -> None:
    limiter = InMemoryRateLimiter()
    first = uuid.uuid4()
    for _ in range(5):
        limiter.acquire(first, POLICY, now_ms=NOW, reserve=0)
    for _ in range(MAX_TRACKED_TENANTS):
        limiter.acquire(uuid.uuid4(), POLICY, now_ms=NOW, reserve=0)

    assert limiter.tracked == MAX_TRACKED_TENANTS
    assert limiter.acquire(first, POLICY, now_ms=NOW, reserve=0).remaining == 4  # evicted: full
