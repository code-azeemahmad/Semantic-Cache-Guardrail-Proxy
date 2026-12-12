"""Admin request-log endpoints: GET /admin/requests and GET /admin/stats (docs/api.md section 2,
T7.6). Same auth and no-store as the rest of the admin API.

Postgres unavailable or too slow (the pool's 2 s command timeout) → 503 `overloaded` with
Retry-After; the chat path never waits on these reads. The cursor is opaque to clients: the
(created_at, row id) of the last row returned plus a short hash of the filter it was issued
under, base64url-encoded and parsed strictly; reused with another filter it is a 400.
"""

import base64
import binascii
import hashlib
from datetime import UTC, datetime
from typing import Annotated, Final

import structlog
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.exc import SQLAlchemyError

from gateway.api.admin import no_store, require_admin, sessions
from gateway.api.admin_log_schemas import (
    LOG_VALIDATOR_MESSAGES,
    GuardrailCount,
    LatencyOut,
    RequestOut,
    RequestPage,
    RequestQuery,
    StatsOut,
    StatsQuery,
    in_time_range,
)
from gateway.api.errors import InvalidRequestError, OverloadedError
from gateway.db import log_queries
from gateway.db.log_queries import NO_CACHE_STATUS, Position, RequestFilter, RequestStats

CURSOR_INVALID: Final = "cursor: is invalid"
LOG_UNAVAILABLE: Final = "request log is temporarily unavailable"
LOG_RETRY_AFTER_S: Final = 5
MAX_ROW_ID: Final = 2**63 - 1
CURSOR_SEPARATOR: Final = "|"
FILTER_TAG_LENGTH: Final = 12  # hex chars of sha256: detects a changed filter, not a secret
HIT_STATUSES: Final = {"l1": "hit_l1", "l2": "hit_l2"}
DB_ERRORS: Final = (SQLAlchemyError, OSError, TimeoutError)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin), Depends(no_store)])


def filter_tag(where: RequestFilter) -> str:
    """A short fingerprint of the filter (times normalised to UTC), stored in the cursor."""
    parts = (
        where.tenant_id,
        where.outcome,
        where.cache_status,
        *(t.astimezone(UTC).isoformat() if t else None for t in (where.since, where.until)),
    )
    digest = hashlib.sha256(repr(parts).encode()).hexdigest()
    return digest[:FILTER_TAG_LENGTH]


def encode_cursor(position: Position, where: RequestFilter) -> str:
    raw = CURSOR_SEPARATOR.join(
        (position.created_at.isoformat(), str(position.row_id), filter_tag(where))
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str, where: RequestFilter) -> Position:
    """The position in a cursor this API issued for this same filter; anything else (a
    forged or damaged cursor, or one from a page with other filters) is a fixed-text 400."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii")
        moment, row_id, tag = raw.split(CURSOR_SEPARATOR)
        created_at = datetime.fromisoformat(moment)
        number = int(row_id)
    except (ValueError, binascii.Error, UnicodeError):
        raise InvalidRequestError(CURSOR_INVALID) from None
    valid = (
        created_at.tzinfo is not None
        and in_time_range(created_at)
        and row_id.isdigit()
        and 0 < number <= MAX_ROW_ID
        and tag == filter_tag(where)
    )
    if not valid:
        raise InvalidRequestError(CURSOR_INVALID)
    return Position(created_at, number)


def _unavailable(error: Exception) -> OverloadedError:
    logger.warning("admin_request_log_unavailable", error_class=type(error).__name__)
    return OverloadedError(LOG_UNAVAILABLE, retry_after_s=LOG_RETRY_AFTER_S)


@router.get("/requests")
async def list_requests(request: Request, query: Annotated[RequestQuery, Query()]) -> RequestPage:
    where = RequestFilter(
        query.tenant_id, query.outcome, query.cache_status, query.since, query.until
    )
    after = decode_cursor(query.cursor, where) if query.cursor is not None else None
    try:
        async with sessions(request)() as session:
            rows = await log_queries.list_requests(
                session, where, after=after, limit=query.limit + 1
            )
    except DB_ERRORS as error:
        raise _unavailable(error) from None
    page = rows[: query.limit]
    has_more = len(rows) > query.limit
    last = Position(page[-1].created_at, page[-1].id) if has_more else None
    next_cursor = encode_cursor(last, where) if last is not None else None
    return RequestPage(
        data=[RequestOut.model_validate(row) for row in page], next_cursor=next_cursor
    )


@router.get("/stats")
async def stats(request: Request, query: Annotated[StatsQuery, Query()]) -> StatsOut:
    try:
        since, until = query.window(datetime.now(UTC))
    except ValueError as error:
        text = str(error)  # only ever a fixed message; checked so a future one cannot echo input
        known = text if text in LOG_VALIDATOR_MESSAGES else InvalidRequestError.default_message
        raise InvalidRequestError(known) from None
    where = RequestFilter(tenant_id=query.tenant_id, since=since, until=until)
    try:
        async with sessions(request)() as session:
            found = await log_queries.request_stats(session, where)
    except DB_ERRORS as error:
        raise _unavailable(error) from None
    return summarize(found, query=query, since=since, until=until)


def summarize(
    found: RequestStats, *, query: StatsQuery, since: datetime, until: datetime
) -> StatsOut:
    """Totals and rates from the grouped counts. Hit rate counts only requests that reached
    the cache step (a cache status other than none), like the Grafana hit-rate panel."""
    by_outcome: dict[str, int] = {}
    by_cache: dict[str, int] = {}
    for (outcome, cache_status), count in found.counts.items():
        by_outcome[outcome] = by_outcome.get(outcome, 0) + count
        by_cache[cache_status] = by_cache.get(cache_status, 0) + count
    reached = sum(n for status, n in by_cache.items() if status != NO_CACHE_STATUS)
    by_layer = (
        {layer: by_cache.get(status, 0) / reached for layer, status in HIT_STATUSES.items()}
        if reached
        else None
    )
    return StatsOut(
        tenant_id=query.tenant_id,
        since=since,
        until=until,
        requests=sum(by_outcome.values()),
        by_outcome=by_outcome,
        by_cache_status=by_cache,
        hit_rate=sum(by_layer.values()) if by_layer is not None else None,
        hit_rate_by_layer=by_layer,
        latency_ms={
            status: LatencyOut(count=s.count, p50_ms=s.p50_ms, p95_ms=s.p95_ms)
            for status, s in found.latency.items()
        },
        guardrails=[
            GuardrailCount(category=category, action=action, count=count)
            for (category, action), count in sorted(found.guardrails.items())
        ],
        tokens_in=found.tokens_in,
        tokens_out=found.tokens_out,
    )
