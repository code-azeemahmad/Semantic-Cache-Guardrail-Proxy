"""Rate limit + budget admission for one request (design steps 4 and 14, ADR-006).

Redis limiter first. On LimiterUnavailableError, switch to the in-memory limiter (half the
limits, no budgets) and probe Redis again at most once per REDIS_PROBE_INTERVAL_MS, so an
outage does not add the Redis timeout to every request; the first successful probe ends
degraded mode (no restart). Both transitions are logged once. Rejections raise 429
`rate_limited` / `budget_exceeded` with Retry-After. Settling never fails a request.
"""

import uuid
from typing import Protocol

import structlog

from gateway.api.errors import BudgetExceededError, RateLimitedError
from gateway.auth.tenant_state import TenantPolicy
from gateway.metrics import prom
from gateway.ratelimit.degraded import InMemoryRateLimiter
from gateway.ratelimit.limiter import Decision, LimiterUnavailableError
from gateway.ratelimit.tokens import Reservation

REDIS_PROBE_INTERVAL_MS = 5_000

logger = structlog.get_logger(__name__)


class SharedLimiter(Protocol):
    async def acquire(
        self, tenant_id: uuid.UUID, policy: TenantPolicy, *, now_ms: int, reserve: int
    ) -> Decision: ...

    async def reconcile(self, reservation: Reservation, actual: int) -> None: ...


class RateLimitGate:
    def __init__(self, shared: SharedLimiter, fallback: InMemoryRateLimiter) -> None:
        self._shared = shared
        self._fallback = fallback
        self._degraded = False
        self._next_probe_ms = 0

    @property
    def degraded(self) -> bool:
        """True while limits come from memory (for /readyz and alerts)."""
        return self._degraded

    async def admit(
        self, tenant_id: uuid.UUID, policy: TenantPolicy, *, now_ms: int, reserve: int
    ) -> Decision:
        """The admitted decision (reconcile it with settle()), or a 429 error."""
        decision = await self._decide(tenant_id, policy, now_ms=now_ms, reserve=reserve)
        if decision.allowed:
            return decision
        prom.record_rate_limited(decision.reason)
        error = BudgetExceededError if decision.reason == "budget" else RateLimitedError
        raise error(retry_after_s=decision.retry_after_s)

    async def settle(self, decision: Decision, actual: int) -> None:
        """Charge the tokens really used. Degraded admissions reserved nothing: no-op."""
        reservation = decision.reservation
        if reservation is None:
            return
        try:
            await self._shared.reconcile(reservation, actual)
        except Exception as exc:  # the answer is out: never fail the request over accounting
            logger.warning(
                "budget_reconcile_failed",
                tenant_id=str(reservation.tenant_id),
                error_class=type(exc).__name__,
            )

    async def _decide(
        self, tenant_id: uuid.UUID, policy: TenantPolicy, *, now_ms: int, reserve: int
    ) -> Decision:
        if self._degraded and now_ms < self._next_probe_ms:
            return self._fallback.acquire(tenant_id, policy, now_ms=now_ms, reserve=reserve)
        try:
            decision = await self._shared.acquire(tenant_id, policy, now_ms=now_ms, reserve=reserve)
        except LimiterUnavailableError:
            if not self._degraded:
                logger.warning("ratelimit_degraded")
            self._degraded = True
            self._next_probe_ms = now_ms + REDIS_PROBE_INTERVAL_MS
            return self._fallback.acquire(tenant_id, policy, now_ms=now_ms, reserve=reserve)
        if self._degraded:
            logger.info("ratelimit_recovered")
            self._degraded = False
        return decision
