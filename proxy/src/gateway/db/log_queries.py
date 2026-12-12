"""Read queries over the request log for the admin API (docs/api.md section 2, T7.6).

Pages are newest first with keyset pagination on (created_at, id), which stays fast at any
depth (no OFFSET). Every query is bounded by a time window or a page size and runs under the
pool's 2 s command timeout. Rows hold labels, counts and timings only, never prompt text.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, func, literal, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.db.models import RequestLog

NO_CACHE_STATUS = "none"  # filter value and stats key for a null cache_status


@dataclass(frozen=True, slots=True)
class RequestFilter:
    tenant_id: uuid.UUID | None = None
    outcome: str | None = None
    cache_status: str | None = None  # NO_CACHE_STATUS selects rows with a null cache_status
    since: datetime | None = None  # inclusive
    until: datetime | None = None  # exclusive

    def __post_init__(self) -> None:
        for moment in (self.since, self.until):
            if moment is not None and moment.tzinfo is None:
                raise ValueError("request-log bounds must be timezone-aware")


@dataclass(frozen=True, slots=True)
class Position:
    """A keyset position: the (created_at, id) of the last row of the previous page."""

    created_at: datetime
    row_id: int


@dataclass(frozen=True, slots=True)
class LatencyStats:
    count: int
    p50_ms: float
    p95_ms: float


@dataclass(frozen=True, slots=True)
class RequestStats:
    counts: dict[tuple[str, str], int] = field(default_factory=dict)  # (outcome, cache) -> n
    latency: dict[str, LatencyStats] = field(default_factory=dict)  # cache status -> stats
    guardrails: dict[tuple[str, str], int] = field(default_factory=dict)  # (category, action)
    tokens_in: int = 0
    tokens_out: int = 0


def _conditions(where: RequestFilter) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if where.tenant_id is not None:
        conditions.append(RequestLog.tenant_id == where.tenant_id)
    if where.outcome is not None:
        conditions.append(RequestLog.outcome == where.outcome)
    if where.cache_status == NO_CACHE_STATUS:
        conditions.append(RequestLog.cache_status.is_(None))
    elif where.cache_status is not None:
        conditions.append(RequestLog.cache_status == where.cache_status)
    if where.since is not None:
        conditions.append(RequestLog.created_at >= where.since)
    if where.until is not None:
        conditions.append(RequestLog.created_at < where.until)
    return conditions


def _cache_key(value: Any) -> str:
    return NO_CACHE_STATUS if value is None else str(value)


async def list_requests(
    session: AsyncSession, where: RequestFilter, *, after: Position | None, limit: int
) -> list[RequestLog]:
    """Up to `limit` rows older than `after` (or the newest), newest first."""
    if limit < 1:
        raise ValueError("limit must be positive")
    statement = select(RequestLog).where(*_conditions(where))
    if after is not None:
        statement = statement.where(
            tuple_(RequestLog.created_at, RequestLog.id)
            < tuple_(literal(after.created_at), literal(after.row_id))
        )
    statement = statement.order_by(RequestLog.created_at.desc(), RequestLog.id.desc()).limit(limit)
    return list((await session.scalars(statement)).all())


async def request_stats(session: AsyncSession, where: RequestFilter) -> RequestStats:
    """Counts by outcome and cache status, latency percentiles by cache status (exact,
    percentile_cont), guardrail findings by category and action, token totals."""
    conditions = _conditions(where)
    count_rows = await session.execute(
        select(
            RequestLog.outcome,
            RequestLog.cache_status,
            func.count(),
            func.coalesce(func.sum(RequestLog.tokens_in), 0),
            func.coalesce(func.sum(RequestLog.tokens_out), 0),
        )
        .where(*conditions)
        .group_by(RequestLog.outcome, RequestLog.cache_status)
    )
    counts: dict[tuple[str, str], int] = {}
    tokens_in = tokens_out = 0
    for outcome, cache_status, count, used_in, used_out in count_rows:
        counts[(str(outcome), _cache_key(cache_status))] = int(count)
        tokens_in += int(used_in)
        tokens_out += int(used_out)

    latency_rows = await session.execute(
        select(
            RequestLog.cache_status,
            func.count(),
            func.percentile_cont(0.5).within_group(RequestLog.latency_ms),
            func.percentile_cont(0.95).within_group(RequestLog.latency_ms),
        )
        .where(*conditions)
        .group_by(RequestLog.cache_status)
    )
    latency = {
        _cache_key(status): LatencyStats(int(count), float(p50), float(p95))
        for status, count, p50, p95 in latency_rows
    }

    flags = func.jsonb_each_text(RequestLog.guardrail_flags).table_valued("key", "value")
    flag_rows = await session.execute(
        select(flags.c.key, flags.c.value, func.count())
        .select_from(RequestLog)
        .join(flags, true())
        .where(*conditions)
        .group_by(flags.c.key, flags.c.value)
    )
    guardrails = {(str(key), str(value)): int(count) for key, value, count in flag_rows}
    return RequestStats(counts, latency, guardrails, tokens_in, tokens_out)
