"""One request-log row (docs/database.md `requests`, T7.2). Pure: no I/O.

`RequestFacts` is a per-request collector: the request-ID middleware puts a fresh one on the
request state, the pipeline fills what it learns (fixed labels, counts, timings; never prompt
or answer text), and when the response has ended the middleware turns it into a frozen
`RequestRow` for the batch writer. Only authenticated chat requests get a row: the log's
tenant and key columns come from the authenticated principal.
"""

import math
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Final

from gateway.db.models import CACHE_STATUSES

UNKNOWN_MODEL: Final = "unknown"  # the request ended before its model was validated
CLIENT_CLOSED_STATUS: Final = 499
HIT_STATUSES: Final = frozenset({"hit_l1", "hit_l2"})
MS_PER_S: Final = 1000
INT4_MAX: Final = 2**31 - 1  # the int columns: one out-of-range value would fail its batch
OTHER: Final = "other"
# Text columns hold fixed labels only (model names from config, error codes, guard categories
# and actions): anything else, e.g. a future caller passing client text, becomes `other`.
LABEL: Final = re.compile(r"[a-z0-9][a-z0-9_.:\-]{0,63}")

# Error code -> outcome (docs/database.md); a code not listed falls back on its status.
_BLOCKED_CODES: Final = frozenset({"blocked_by_guardrail", "prompt_too_long", "output_blocked"})
_OVERLOADED_CODES: Final = frozenset({"overloaded", "guardrail_unavailable"})
_UPSTREAM_CODES: Final = frozenset({"upstream_error", "upstream_unavailable", "upstream_timeout"})


@dataclass(slots=True)
class RequestFacts:
    """What the pipeline learned about one request. Mutable on purpose: one writer at a time
    (the request's own task and its response hooks), read once at the end."""

    model_requested: str | None = None  # only a validated name (route.requested)
    model_used: str | None = None
    cache_status: str | None = None
    similarity: float | None = None
    stream: bool = False
    ttft_ms: int | None = None
    queue_wait_ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    guardrail_flags: dict[str, str] = field(default_factory=dict)  # category -> action
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class RequestRow:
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

    def as_insert(self) -> dict[str, Any]:
        return asdict(self)


def outcome_for(status: int | None, error_code: str | None) -> str:
    if status is None or status == CLIENT_CLOSED_STATUS:
        return "client_cancelled"
    if status < 400:
        return "ok"
    if status == 429:
        return "rate_limited"
    if error_code in _BLOCKED_CODES:
        return "blocked"
    if error_code in _OVERLOADED_CODES:
        return "overloaded"
    if error_code in _UPSTREAM_CODES:
        return "upstream_error"
    if 400 <= status < 500:
        return "invalid_request"
    return "error"


def to_ms(seconds: float) -> int:
    return max(0, math.ceil(seconds * MS_PER_S - 0.5))  # rounded half up, never negative


def _count(value: int) -> int:
    return min(max(value, 0), INT4_MAX)


def _label(value: str) -> str:
    return value if LABEL.fullmatch(value) else OTHER


def _optional_label(value: str | None) -> str | None:
    return None if value is None else _label(value)


def build_row(
    facts: RequestFacts,
    *,
    request_id: uuid.UUID,
    client_request_id: uuid.UUID | None,
    tenant_id: uuid.UUID,
    api_key_id: uuid.UUID,
    created_at: datetime,
    status: int | None,
    latency_s: float,
) -> RequestRow:
    cache_status = facts.cache_status if facts.cache_status in CACHE_STATUSES else None
    hit = cache_status in HIT_STATUSES
    return RequestRow(
        request_id=request_id,
        client_request_id=client_request_id,
        tenant_id=tenant_id,
        api_key_id=api_key_id,
        created_at=created_at,
        model_requested=_label(facts.model_requested or UNKNOWN_MODEL),
        model_used=None if hit else _optional_label(facts.model_used),
        cache_status=cache_status,
        similarity=facts.similarity,
        status_code=CLIENT_CLOSED_STATUS if status is None else status,
        outcome=outcome_for(status, facts.error_code),
        stream=facts.stream,
        latency_ms=_count(to_ms(latency_s)),
        ttft_ms=None if facts.ttft_ms is None else _count(facts.ttft_ms),
        queue_wait_ms=_count(facts.queue_wait_ms),
        tokens_in=_count(facts.tokens_in),
        tokens_out=_count(facts.tokens_out),
        guardrail_flags={_label(k): _label(v) for k, v in facts.guardrail_flags.items()},
        error_code=_optional_label(facts.error_code),
    )
