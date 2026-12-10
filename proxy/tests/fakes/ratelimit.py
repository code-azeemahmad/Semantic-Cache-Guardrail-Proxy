"""In-process stand-in for the Redis limiter, for API tests: records admissions and
settlements; scripted rejections; `down` to exercise degraded mode."""

import asyncio
import datetime
import uuid
from dataclasses import dataclass, field

from gateway.auth.tenant_state import TenantPolicy
from gateway.ratelimit.degraded import InMemoryRateLimiter
from gateway.ratelimit.gate import RateLimitGate
from gateway.ratelimit.limiter import Decision, LimiterUnavailableError
from gateway.ratelimit.tokens import Reservation

FAKE_DAY = datetime.date(2026, 12, 10)
FAKE_REMAINING = 7


@dataclass
class RecordingLimiter:
    reject: Decision | None = None
    down: bool = False
    reconcile_error: Exception | None = None
    reconcile_delay_s: float = 0.0
    admitted: list[tuple[uuid.UUID, int]] = field(default_factory=list)
    settled: list[tuple[Reservation, int]] = field(default_factory=list)

    async def acquire(
        self, tenant_id: uuid.UUID, policy: TenantPolicy, *, now_ms: int, reserve: int
    ) -> Decision:
        if self.down:
            raise LimiterUnavailableError
        if self.reject is not None:
            return self.reject
        self.admitted.append((tenant_id, reserve))
        return Decision(True, FAKE_REMAINING, 0, "ok", Reservation(tenant_id, FAKE_DAY, reserve))

    async def reconcile(self, reservation: Reservation, actual: int) -> None:
        self.settled.append((reservation, actual))
        if self.reconcile_delay_s:
            await asyncio.sleep(self.reconcile_delay_s)
        if self.reconcile_error is not None:
            raise self.reconcile_error


def make_rate_gate(limiter: RecordingLimiter | None = None) -> RateLimitGate:
    return RateLimitGate(limiter or RecordingLimiter(), InMemoryRateLimiter())
