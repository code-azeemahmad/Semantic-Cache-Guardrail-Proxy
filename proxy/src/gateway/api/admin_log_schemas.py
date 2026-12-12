"""Query and response models for the request-log admin endpoints (docs/api.md section 2, T7.6).

Query models forbid unknown parameters. Validator messages are fixed text (LOG_VALIDATOR_MESSAGES)
so a 400 never echoes input. Responses carry labels, counts and timings only: the request log
never holds prompt or answer text (docs/database.md).
"""

import uuid
from datetime import datetime, timedelta
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_CURSOR_LENGTH = 200
STATS_DEFAULT_WINDOW = timedelta(hours=24)
STATS_MAX_WINDOW = timedelta(days=30)  # the request log keeps 30 days (scheduler prune)

WINDOW_INVALID = "since must be before until"
WINDOW_TOO_LONG = "the window must be at most 30 days"
TIME_OUT_OF_RANGE = "is out of range"
LOG_VALIDATOR_MESSAGES = frozenset({WINDOW_INVALID, WINDOW_TOO_LONG, TIME_OUT_OF_RANGE})
EARLIEST_YEAR, LATEST_YEAR = 2000, 9000  # far from datetime's limits, so window arithmetic is safe


def in_time_range(moment: datetime) -> bool:
    return EARLIEST_YEAR <= moment.year <= LATEST_YEAR


def _bounded(moment: datetime) -> datetime:
    if not in_time_range(moment):
        raise ValueError(TIME_OUT_OF_RANGE)
    return moment


QueryTime = Annotated[AwareDatetime, AfterValidator(_bounded)]

# Same values as db.models.OUTCOMES / CACHE_STATUSES (a unit test keeps them equal).
Outcome = Literal[
    "ok",
    "blocked",
    "rate_limited",
    "overloaded",
    "upstream_error",
    "client_cancelled",
    "invalid_request",
    "error",
]
CacheStatusFilter = Literal[
    "hit_l1", "hit_l2", "miss", "bypass", "ineligible", "none"
]  # none: no cache status (db.log_queries.NO_CACHE_STATUS)


class _Query(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RequestQuery(_Query):
    tenant_id: uuid.UUID | None = None
    outcome: Outcome | None = None
    cache_status: CacheStatusFilter | None = None
    since: QueryTime | None = None  # inclusive
    until: QueryTime | None = None  # exclusive
    limit: int = Field(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE)
    cursor: str | None = Field(None, min_length=1, max_length=MAX_CURSOR_LENGTH)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.since is not None and self.until is not None and self.since >= self.until:
            raise ValueError(WINDOW_INVALID)
        return self


class StatsQuery(_Query):
    tenant_id: uuid.UUID | None = None
    since: QueryTime | None = None  # default: until - 24 h
    until: QueryTime | None = None  # default: now

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        """The [since, until) window with defaults applied. Raises ValueError with one of the
        fixed LOG_VALIDATOR_MESSAGES (the route turns it into a 400)."""
        until = self.until or now
        since = self.since or until - STATS_DEFAULT_WINDOW
        if since >= until:
            raise ValueError(WINDOW_INVALID)
        if until - since > STATS_MAX_WINDOW:
            raise ValueError(WINDOW_TOO_LONG)
        return since, until


class RequestOut(BaseModel):
    """One request-log row. The internal row id is not exposed (the cursor carries it)."""

    model_config = ConfigDict(from_attributes=True)

    request_id: uuid.UUID
    client_request_id: uuid.UUID | None
    tenant_id: uuid.UUID
    api_key_id: uuid.UUID
    created_at: datetime
    model_requested: str
    model_used: str | None
    cache_status: str | None
    similarity: float | None
    status_code: int
    outcome: str
    stream: bool
    latency_ms: int
    ttft_ms: int | None
    queue_wait_ms: int
    tokens_in: int
    tokens_out: int
    guardrail_flags: dict[str, str]
    error_code: str | None


class RequestPage(BaseModel):
    data: list[RequestOut]
    next_cursor: str | None  # null on the last page


class LatencyOut(BaseModel):
    count: int
    p50_ms: float
    p95_ms: float


class GuardrailCount(BaseModel):
    category: str
    action: str
    count: int


class StatsOut(BaseModel):
    tenant_id: uuid.UUID | None
    since: datetime
    until: datetime
    requests: int
    by_outcome: dict[str, int]
    by_cache_status: dict[str, int]  # "none": ended before the cache step
    hit_rate: float | None  # (hit_l1 + hit_l2) / rows with a cache status; null if none
    hit_rate_by_layer: dict[str, float] | None  # "l1", "l2"
    latency_ms: dict[str, LatencyOut]  # by cache status, "none" included
    guardrails: list[GuardrailCount]
    tokens_in: int
    tokens_out: int


LOG_FIELD_NAMES = frozenset(RequestQuery.model_fields) | frozenset(StatsQuery.model_fields)
