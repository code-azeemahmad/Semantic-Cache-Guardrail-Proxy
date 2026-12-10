"""In-memory rate limiter for while Redis is down (ADR-006, docs/failure-modes.md FM-2).

Conservative: half the policy's burst and half its rate (at least 1 each), because one
process cannot see what Redis would have counted, and the outage itself is a reason to shed.
Daily budgets are not enforced (nothing is reserved, so nothing is reconciled). One process
(ADR-001) and no await between read and write make each call atomic. Memory is bounded: the
least recently used tenant is dropped past MAX_TRACKED_TENANTS (it comes back with a full,
halved bucket). The bucket rules match token_bucket.lua.
"""

import math
import uuid
from collections import OrderedDict
from dataclasses import dataclass

from gateway.auth.tenant_state import TenantPolicy
from gateway.ratelimit.limiter import MS_PER_MINUTE, REQUEST_COST, Decision

MAX_TRACKED_TENANTS = 10_000
DEGRADED_FACTOR = 2  # divide burst and rpm by this while degraded


@dataclass(slots=True)
class _Bucket:
    tokens: float
    ts: int


def degraded_limits(policy: TenantPolicy) -> tuple[int, int]:
    """(capacity, rpm) used while degraded."""
    return (
        max(1, policy.burst // DEGRADED_FACTOR),
        max(1, policy.rpm // DEGRADED_FACTOR),
    )


class InMemoryRateLimiter:
    def __init__(self) -> None:
        self._buckets: OrderedDict[uuid.UUID, _Bucket] = OrderedDict()

    @property
    def tracked(self) -> int:
        return len(self._buckets)

    def acquire(
        self, tenant_id: uuid.UUID, policy: TenantPolicy, *, now_ms: int, reserve: int
    ) -> Decision:
        """`reserve` is accepted for the same call shape and ignored: no budgets here."""
        capacity, rpm = degraded_limits(policy)
        refill_per_ms = rpm / MS_PER_MINUTE
        bucket = self._buckets.get(tenant_id)
        if bucket is None:
            bucket = _Bucket(tokens=capacity, ts=now_ms)
        tokens = min(capacity, bucket.tokens + max(0, now_ms - bucket.ts) * refill_per_ms)
        if tokens < REQUEST_COST:
            retry_ms = math.ceil((REQUEST_COST - tokens) / refill_per_ms)
            return Decision(False, math.floor(tokens), retry_ms, "rate")
        bucket.tokens, bucket.ts = tokens - REQUEST_COST, max(bucket.ts, now_ms)
        self._remember(tenant_id, bucket)
        return Decision(True, math.floor(bucket.tokens), 0, "ok")

    def _remember(self, tenant_id: uuid.UUID, bucket: _Bucket) -> None:
        self._buckets[tenant_id] = bucket
        self._buckets.move_to_end(tenant_id)
        while len(self._buckets) > MAX_TRACKED_TENANTS:
            self._buckets.popitem(last=False)
