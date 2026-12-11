"""RateLimitGate: Redis limiter first, in-memory limiter while Redis is down (ADR-006),
429 with Retry-After on rejection, reconciliation that never fails a request."""

import datetime
import io
import json
import uuid
from dataclasses import dataclass, field

import pytest
from prometheus_client import REGISTRY

from gateway.api.errors import BudgetExceededError, RateLimitedError
from gateway.auth.tenant_state import TenantPolicy
from gateway.config import Settings
from gateway.logs import configure_logging
from gateway.ratelimit.degraded import InMemoryRateLimiter
from gateway.ratelimit.gate import REDIS_PROBE_INTERVAL_MS, RateLimitGate
from gateway.ratelimit.limiter import Decision, LimiterUnavailableError
from gateway.ratelimit.tokens import Reservation
from tests.fakes.auth import DEFAULT_POLICY

NOW = 1_765_000_000_000
TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
POLICY = DEFAULT_POLICY.model_copy(update={"rpm": 60, "burst": 10})
DAY = datetime.date(2025, 12, 6)


@dataclass
class FakeRedisLimiter:
    down: bool = False
    reply: Decision | None = None
    calls: int = 0
    reconciled: list[tuple[Reservation, int]] = field(default_factory=list)

    async def acquire(
        self, tenant_id: uuid.UUID, policy: TenantPolicy, *, now_ms: int, reserve: int
    ) -> Decision:
        self.calls += 1
        if self.down:
            raise LimiterUnavailableError
        if self.reply is not None:
            return self.reply
        return Decision(True, 9, 0, "ok", Reservation(tenant_id, DAY, reserve))

    async def reconcile(self, reservation: Reservation, actual: int) -> None:
        if self.down:
            raise LimiterUnavailableError
        self.reconciled.append((reservation, actual))


def gate(redis: FakeRedisLimiter) -> RateLimitGate:
    return RateLimitGate(redis, InMemoryRateLimiter())


@pytest.fixture
def logs() -> io.StringIO:
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    return stream


def events(stream: io.StringIO) -> list[str]:
    return [json.loads(line)["event"] for line in stream.getvalue().splitlines()]


async def test_redis_decision_is_used_when_redis_is_up() -> None:
    limiter = gate(FakeRedisLimiter())
    decision = await limiter.admit(TENANT, POLICY, now_ms=NOW, reserve=300)

    assert decision.reservation == Reservation(TENANT, DAY, 300)
    assert not limiter.degraded


@pytest.mark.parametrize(
    ("reason", "error", "code"),
    [
        ("rate", RateLimitedError, "rate_limited"),
        ("budget", BudgetExceededError, "budget_exceeded"),
    ],
)
async def test_rejection_is_429_with_retry_after(
    reason: str, error: type[RateLimitedError], code: str
) -> None:
    redis = FakeRedisLimiter(reply=Decision(False, 0, 1500, reason))  # type: ignore[arg-type]

    counted = REGISTRY.get_sample_value("rate_limited_total", {"reason": reason}) or 0.0

    with pytest.raises(error) as exc:
        await gate(redis).admit(TENANT, POLICY, now_ms=NOW, reserve=1)

    assert (exc.value.status_code, exc.value.code, exc.value.retry_after_s) == (429, code, 2)
    assert REGISTRY.get_sample_value("rate_limited_total", {"reason": reason}) == counted + 1


async def test_redis_down_switches_to_the_in_memory_limiter(logs: io.StringIO) -> None:
    redis = FakeRedisLimiter(down=True)
    limiter = gate(redis)

    admitted = [await limiter.admit(TENANT, POLICY, now_ms=NOW, reserve=10**9) for _ in range(5)]
    with pytest.raises(RateLimitedError):  # half the burst while degraded
        await limiter.admit(TENANT, POLICY, now_ms=NOW, reserve=0)

    assert limiter.degraded and all(d.reservation is None for d in admitted)  # no budgets
    assert events(logs).count("ratelimit_degraded") == 1  # logged on the transition only


async def test_redis_is_probed_at_most_once_per_interval_while_degraded() -> None:
    redis = FakeRedisLimiter(down=True)
    limiter = gate(redis)
    for offset in range(0, REDIS_PROBE_INTERVAL_MS, 100):
        await limiter.admit(uuid.uuid4(), POLICY, now_ms=NOW + offset, reserve=0)
    assert redis.calls == 1  # each probe can cost the 0.5 s Redis timeout

    await limiter.admit(uuid.uuid4(), POLICY, now_ms=NOW + REDIS_PROBE_INTERVAL_MS, reserve=0)
    assert redis.calls == 2


async def test_recovers_automatically_when_redis_answers_again(logs: io.StringIO) -> None:
    redis = FakeRedisLimiter(down=True)
    limiter = gate(redis)
    await limiter.admit(TENANT, POLICY, now_ms=NOW, reserve=0)
    redis.down = False

    decision = await limiter.admit(TENANT, POLICY, now_ms=NOW + REDIS_PROBE_INTERVAL_MS, reserve=50)

    assert decision.reservation is not None and not limiter.degraded
    assert events(logs).count("ratelimit_recovered") == 1


async def test_reconcile_goes_to_redis_and_skips_degraded_admissions() -> None:
    redis = FakeRedisLimiter()
    limiter = gate(redis)
    admitted = await limiter.admit(TENANT, POLICY, now_ms=NOW, reserve=300)

    await limiter.settle(admitted, actual=120)
    await limiter.settle(Decision(True, 3, 0, "ok"), actual=120)  # degraded: no reservation

    assert redis.reconciled == [(Reservation(TENANT, DAY, 300), 120)]


async def test_reconcile_failure_is_logged_and_swallowed(logs: io.StringIO) -> None:
    redis = FakeRedisLimiter()
    limiter = gate(redis)
    admitted = await limiter.admit(TENANT, POLICY, now_ms=NOW, reserve=300)
    redis.down = True

    await limiter.settle(admitted, actual=120)  # the answer was already sent: never raise

    assert "budget_reconcile_failed" in events(logs)
