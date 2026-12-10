"""Per-tenant rate limit and daily token budget: one Redis Lua call (design step 4).

`token_bucket.lua` is loaded once and called with EVALSHA; redis-py's Script reloads it on
NOSCRIPT (e.g. after a Redis restart) and retries. Time is a parameter (`now_ms`), so tests
and the caller decide the clock. Redis errors become LimiterUnavailableError: the caller
switches to the degraded in-memory limiter (T2.9, ADR-006), never fails the request open
silently here.
"""

import math
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib.resources import files
from typing import Literal

from redis.asyncio import Redis
from redis.exceptions import RedisError

from gateway.auth.tenant_state import TenantPolicy
from gateway.ratelimit.keys import budget_key, ms_until_next_utc_day, rate_key, utc_day
from gateway.ratelimit.tokens import Reservation, reconcile_delta

REQUEST_COST = 1  # bucket tokens per request
BUDGET_TTL_S = 48 * 3600  # docs/database.md section 2
MS_PER_MINUTE = 60_000
SCRIPT = files("gateway.ratelimit").joinpath("token_bucket.lua").read_text(encoding="utf-8")
# Adjust a day counter only while it exists: INCRBY on an expired key would create a counter
# with no TTL that never goes away.
RECONCILE_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  return redis.call('INCRBY', KEYS[1], ARGV[1])
end
return false
"""

Reason = Literal["ok", "rate", "budget"]
REASONS: dict[int, Reason] = {0: "ok", 1: "rate", 2: "budget"}


class LimiterUnavailableError(Exception):
    """Redis could not run the limiter script (connection, timeout, script error)."""


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    remaining: int  # whole bucket tokens left (X-RateLimit-Remaining)
    retry_after_ms: int
    reason: Reason
    reservation: Reservation | None = None  # set when admitted: reconcile it after the call

    @property
    def retry_after_s(self) -> int:
        """Whole seconds for Retry-After, rounded up, at least 1."""
        return max(1, math.ceil(self.retry_after_ms / 1000))

    @classmethod
    def from_reply(cls, reply: object) -> "Decision":
        if (
            not isinstance(reply, list)
            or len(reply) != 4  # noqa: PLR2004 - the script's reply shape
            or not all(isinstance(value, int) for value in reply)
            or reply[3] not in REASONS
        ):
            raise ValueError("unexpected limiter reply")
        allowed, remaining, retry_after_ms, reason = reply
        return cls(bool(allowed), remaining, retry_after_ms, REASONS[reason])


def script_args(
    policy: TenantPolicy, *, now_ms: int, reserve: int, budget_retry_ms: int
) -> list[int | str]:
    if not isinstance(reserve, int) or reserve < 0:
        raise ValueError("reserve must be a non-negative integer")
    return [
        policy.burst,
        repr(policy.rpm / MS_PER_MINUTE),  # full float precision for Lua's tonumber
        now_ms,
        REQUEST_COST,
        policy.daily_token_budget,
        reserve,
        BUDGET_TTL_S,
        budget_retry_ms,
    ]


class RedisRateLimiter:
    def __init__(self, redis: "Redis") -> None:
        self._redis = redis
        self._script = redis.register_script(SCRIPT)
        self._reconcile = redis.register_script(RECONCILE_SCRIPT)

    async def load(self) -> None:
        """SCRIPT LOAD at startup, so the first request does not pay for it. Optional:
        a missing script is loaded on first use anyway."""
        try:
            await self._redis.script_load(SCRIPT)
        except (RedisError, OSError) as exc:
            raise LimiterUnavailableError from exc

    async def acquire(
        self, tenant_id: uuid.UUID, policy: TenantPolicy, *, now_ms: int, reserve: int
    ) -> Decision:
        """Take one bucket token and reserve `reserve` budget tokens, or change nothing."""
        day = utc_day(datetime.fromtimestamp(now_ms / 1000, UTC))
        args = script_args(
            policy, now_ms=now_ms, reserve=reserve, budget_retry_ms=ms_until_next_utc_day(now_ms)
        )
        try:
            reply = await self._script(
                keys=[rate_key(tenant_id), budget_key(tenant_id, day)], args=args
            )
        except (RedisError, OSError) as exc:
            raise LimiterUnavailableError from exc
        decision = Decision.from_reply(reply)
        if not decision.allowed:
            return decision
        return replace(decision, reservation=Reservation(tenant_id, day, reserve))

    async def reconcile(self, reservation: Reservation, actual: int) -> None:
        """Settle a reservation with the tokens really used, on its own day counter.
        Best effort for the caller: a failure here must not fail the answered request."""
        delta = reconcile_delta(reservation, actual)
        if delta == 0:
            return
        key = budget_key(reservation.tenant_id, reservation.day)
        try:
            await self._reconcile(keys=[key], args=[delta])
        except (RedisError, OSError) as exc:
            raise LimiterUnavailableError from exc
