"""GET /admin/requests and /admin/stats without Postgres (T7.6): cursor, validation, stats
arithmetic, auth first, and 503 when the log cannot be read. Real queries: integration
tests/integration/test_admin_log.py."""

import base64
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, get_args

import pytest
import structlog
import structlog.testing
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gateway.api.admin_log import (
    CURSOR_INVALID,
    decode_cursor,
    encode_cursor,
    filter_tag,
    summarize,
)
from gateway.api.admin_log_schemas import (
    MAX_PAGE_SIZE,
    WINDOW_INVALID,
    WINDOW_TOO_LONG,
    CacheStatusFilter,
    Outcome,
    StatsQuery,
)
from gateway.api.errors import InvalidRequestError
from gateway.config import Settings
from gateway.db import log_queries
from gateway.db.log_queries import LatencyStats, Position, RequestFilter, RequestStats
from gateway.db.models import CACHE_STATUSES, OUTCOMES
from gateway.main import create_app
from tests.fakes.auth import TEST_ADMIN_TOKEN, TEST_KEY, make_authenticator
from tests.fakes.ratelimit import make_rate_gate

ADMIN = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
UNREACHABLE_DB = "postgresql+asyncpg://user:pw@127.0.0.1:1/none"


def app() -> FastAPI:
    settings = Settings(_env_file=None, admin_token=TEST_ADMIN_TOKEN)  # type: ignore[call-arg]
    application = create_app(
        settings, authenticator=make_authenticator(), rate_gate=make_rate_gate()
    )
    engine = create_async_engine(UNREACHABLE_DB, connect_args={"timeout": 1})
    application.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
    return application


@pytest.fixture
def http() -> Iterator[TestClient]:
    with TestClient(app()) as client:
        yield client


def message(response: Any) -> str:
    return str(response.json()["error"]["message"])


# --- cursor -------------------------------------------------------------------------------


ANY = RequestFilter()
TAG = filter_tag(ANY)


def test_a_cursor_round_trips() -> None:
    position = Position(datetime(2026, 12, 12, 9, 0, 0, 123456, tzinfo=UTC), 42)

    assert decode_cursor(encode_cursor(position, ANY), ANY) == position


def encoded(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "!!!",
        encoded("2026-12-12T09:00:00+00:00"),  # no id
        encoded("2026-12-12T09:00:00+00:00|5"),  # no filter tag
        encoded(f"2026-12-12T09:00:00|5|{TAG}"),  # naive time
        encoded(f"2026-12-12T09:00:00+00:00|0|{TAG}"),
        encoded(f"2026-12-12T09:00:00+00:00|-5|{TAG}"),
        encoded(f"2026-12-12T09:00:00+00:00|+5|{TAG}"),
        encoded(f"2026-12-12T09:00:00+00:00|5|{TAG}|6"),
        encoded(f"2026-12-12T09:00:00+00:00|{2**63}|{TAG}"),
        encoded(f"2026-12-12T09:00:00+00:00|5|{'0' * 12}"),  # a tag for no filter we issued
        encoded(f"not a time|5|{TAG}"),
        base64.urlsafe_b64encode(f"é|5|{TAG}".encode()).decode(),
    ],
)
def test_a_cursor_not_issued_by_the_api_is_a_fixed_400(cursor: str) -> None:
    with pytest.raises(InvalidRequestError) as raised:
        decode_cursor(cursor, ANY)

    assert raised.value.message == CURSOR_INVALID


def test_a_cursor_only_works_with_the_filter_it_was_issued_under() -> None:
    position = Position(NOW, 7)
    acme = RequestFilter(tenant_id=uuid.UUID(int=1))
    cursor = encode_cursor(position, acme)

    for other in (ANY, RequestFilter(tenant_id=uuid.UUID(int=2)), replace(acme, outcome="ok")):
        with pytest.raises(InvalidRequestError):
            decode_cursor(cursor, other)
    same_instant = RequestFilter(since=NOW.astimezone(timezone(timedelta(hours=5))))
    assert (
        decode_cursor(encode_cursor(position, RequestFilter(since=NOW)), same_instant) == position
    )


# --- query models and stats arithmetic ----------------------------------------------------


def test_filter_values_match_the_schema_constraints() -> None:
    assert set(get_args(Outcome)) == set(OUTCOMES)
    assert set(get_args(CacheStatusFilter)) == {*CACHE_STATUSES, log_queries.NO_CACHE_STATUS}


def test_the_stats_window_defaults_to_the_last_24_hours() -> None:
    assert StatsQuery().window(NOW) == (NOW - timedelta(hours=24), NOW)
    since = NOW - timedelta(days=2)
    assert StatsQuery(since=since).window(NOW) == (since, NOW)


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        (StatsQuery(since=NOW, until=NOW), WINDOW_INVALID),
        (StatsQuery(since=NOW + timedelta(hours=1)), WINDOW_INVALID),  # until defaults to now
        (StatsQuery(since=NOW - timedelta(days=31)), WINDOW_TOO_LONG),
        (
            StatsQuery(until=NOW - timedelta(days=1), since=NOW - timedelta(days=40)),
            WINDOW_TOO_LONG,
        ),
    ],
)
def test_bad_stats_windows_are_refused(query: StatsQuery, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        query.window(NOW)


def test_summarize_counts_hit_rates_over_requests_that_reached_the_cache() -> None:
    found = RequestStats(
        counts={
            ("ok", "hit_l1"): 3,
            ("ok", "hit_l2"): 1,
            ("ok", "miss"): 4,
            ("rate_limited", "none"): 5,  # never reached the cache step: not in the hit rate
            ("upstream_error", "miss"): 2,
        },
        latency={"hit_l1": LatencyStats(3, 10.0, 12.5)},
        guardrails={("pii", "redact"): 2, ("banned_pattern", "block"): 1},
        tokens_in=100,
        tokens_out=50,
    )

    out = summarize(found, query=StatsQuery(), since=NOW - timedelta(hours=1), until=NOW)

    assert out.requests == 15
    assert out.by_outcome == {"ok": 8, "rate_limited": 5, "upstream_error": 2}
    assert out.by_cache_status == {"hit_l1": 3, "hit_l2": 1, "miss": 6, "none": 5}
    assert out.hit_rate == pytest.approx(0.4)
    assert out.hit_rate_by_layer == {"l1": pytest.approx(0.3), "l2": pytest.approx(0.1)}
    assert out.latency_ms["hit_l1"].p95_ms == 12.5
    assert [(g.category, g.action) for g in out.guardrails] == [
        ("banned_pattern", "block"),
        ("pii", "redact"),
    ]
    assert (out.tokens_in, out.tokens_out) == (100, 50)


def test_summarize_has_no_hit_rate_when_nothing_reached_the_cache() -> None:
    found = RequestStats(counts={("rate_limited", "none"): 2})

    out = summarize(found, query=StatsQuery(), since=NOW - timedelta(hours=1), until=NOW)

    assert out.hit_rate is None and out.hit_rate_by_layer is None
    assert out.requests == 2


def test_summarize_of_an_empty_window_is_zero_requests() -> None:
    out = summarize(RequestStats(), query=StatsQuery(), since=NOW - timedelta(hours=1), until=NOW)

    assert out.requests == 0 and out.hit_rate is None and out.latency_ms == {}


# --- endpoints ----------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/admin/requests?bogus=1", "/admin/stats?since=garbage"])
def test_auth_is_checked_before_query_validation(http: TestClient, path: str) -> None:
    response = http.get(path)

    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"  # admin errors too


@pytest.mark.parametrize("path", ["/admin/requests", "/admin/stats"])
@pytest.mark.parametrize(
    "token",
    [TEST_KEY, TEST_ADMIN_TOKEN[:-1], TEST_ADMIN_TOKEN + "x"],
    ids=["tenant-api-key", "admin-token-short", "admin-token-long"],
)
def test_a_tenant_key_or_near_miss_token_is_401(http: TestClient, path: str, token: str) -> None:
    response = http.get(path, headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"


def test_a_cursor_from_another_filter_is_400_through_the_endpoint(http: TestClient) -> None:
    cursor = encode_cursor(Position(NOW, 7), RequestFilter(tenant_id=uuid.UUID(int=1)))

    response = http.get(f"/admin/requests?cursor={cursor}", headers=ADMIN)

    assert response.status_code == 400
    assert message(response) == CURSOR_INVALID


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("/admin/requests?bogus=1", "request has an unsupported query parameter"),
        (f"/admin/requests?limit={MAX_PAGE_SIZE + 1}", "limit: is out of range"),
        ("/admin/requests?limit=0", "limit: is out of range"),
        ("/admin/requests?outcome=weird", "outcome: has an unsupported value"),
        ("/admin/requests?cache_status=hit_l3", "cache_status: has an unsupported value"),
        ("/admin/requests?since=2026-12-12T09:00:00", "since: must include a time zone"),
        ("/admin/requests?tenant_id=not-a-uuid", "tenant_id: is invalid"),
        (
            "/admin/requests?since=2026-12-12T09:00:00Z&until=2026-12-12T08:00:00Z",
            WINDOW_INVALID,
        ),
        ("/admin/requests?cursor=!!!", CURSOR_INVALID),
        ("/admin/stats?since=2026-01-01T00:00:00Z&until=2026-12-12T00:00:00Z", WINDOW_TOO_LONG),
        ("/admin/stats?tenant_id=x&bogus=secret-value", "tenant_id: is invalid"),
    ],
)
def test_bad_queries_are_400_with_fixed_text(http: TestClient, path: str, text: str) -> None:
    response = http.get(path, headers=ADMIN)

    assert response.status_code == 400
    assert message(response) == text
    assert "bogus" not in response.text and "secret-value" not in response.text


@pytest.mark.parametrize("path", ["/admin/requests", "/admin/stats"])
def test_an_unreachable_database_is_503_with_retry_after(http: TestClient, path: str) -> None:
    response = http.get(path, headers=ADMIN)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert message(response) == "request log is temporarily unavailable"
    assert response.headers["cache-control"] == "no-store"


def test_a_query_timeout_is_503(http: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(*_: Any, **__: Any) -> RequestStats:
        raise OperationalError("SELECT", {}, TimeoutError())

    monkeypatch.setattr(log_queries, "request_stats", slow)

    response = http.get("/admin/stats", headers=ADMIN)

    assert response.status_code == 503


def test_a_page_has_a_cursor_only_when_more_rows_exist(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def row(minute: int, row_id: int) -> Any:
        values = {
            "id": row_id,
            "request_id": uuid.uuid4(),
            "client_request_id": None,
            "tenant_id": uuid.uuid4(),
            "api_key_id": uuid.uuid4(),
            "created_at": NOW - timedelta(minutes=minute),
            "model_requested": "default",
            "model_used": None,
            "cache_status": "hit_l1",
            "similarity": None,
            "status_code": 200,
            "outcome": "ok",
            "stream": False,
            "latency_ms": 9,
            "ttft_ms": None,
            "queue_wait_ms": 0,
            "tokens_in": 3,
            "tokens_out": 4,
            "guardrail_flags": {},
            "error_code": None,
        }
        return type("Row", (), values)()

    stored = [row(1, 30), row(2, 20), row(3, 10)]

    async def fake(_: Any, where: Any, *, after: Any, limit: int) -> list[Any]:
        calls.append({"after": after, "limit": limit})
        return stored[:limit]

    monkeypatch.setattr(log_queries, "list_requests", fake)

    first = http.get("/admin/requests?limit=2", headers=ADMIN).json()
    last = http.get("/admin/requests?limit=3", headers=ADMIN).json()

    assert calls[0]["limit"] == 3  # one extra row tells whether another page exists
    assert len(first["data"]) == 2
    assert decode_cursor(first["next_cursor"], ANY) == Position(stored[1].created_at, 20)
    assert "id" not in first["data"][0]  # the internal row id is only inside the cursor
    assert last["next_cursor"] is None


# --- review follow-ups: extreme times, log content, no echo of PII-shaped input ----------

PII_EMAIL = "jane.doe@example.com"
PII_SSN = "123-45-6789"


@pytest.mark.parametrize(
    "path",
    [
        "/admin/stats?until=0001-01-01T00:00:00Z",  # was a 500 (date arithmetic overflow)
        "/admin/stats?since=9999-12-31T00:00:00Z",
        "/admin/requests?since=1970-01-01T00:00:00Z",
        "/admin/requests?until=9999-12-31T23:59:59Z",
    ],
)
def test_times_outside_2000_to_9000_are_400(http: TestClient, path: str) -> None:
    response = http.get(path, headers=ADMIN)

    assert response.status_code == 400
    assert message(response).endswith(": is out of range")


def test_a_cursor_with_an_extreme_time_is_400(http: TestClient) -> None:
    cursor = encode_cursor(Position(datetime(1, 1, 2, tzinfo=UTC), 7), ANY)

    response = http.get(f"/admin/requests?cursor={cursor}", headers=ADMIN)

    assert response.status_code == 400
    assert message(response) == CURSOR_INVALID


def test_the_unavailable_event_carries_the_error_class_only(http: TestClient) -> None:
    with structlog.testing.capture_logs() as logs:
        response = http.get("/admin/requests", headers=ADMIN)

    assert response.status_code == 503
    (event,) = [e for e in logs if e["event"] == "admin_request_log_unavailable"]
    assert set(event) == {"event", "log_level", "error_class"}
    assert "127.0.0.1" not in str(logs) and "pw" not in str(event)


@pytest.mark.parametrize(
    "query",
    [
        f"messages={PII_EMAIL}",  # an unknown parameter that is a chat field name
        f"{PII_EMAIL}=1",  # PII as a parameter name
        f"since={PII_SSN}",
        f"tenant_id={PII_EMAIL}",
        f"cursor={base64.urlsafe_b64encode(PII_EMAIL.encode()).decode()}",
        f"cursor={PII_SSN}",
    ],
)
def test_pii_shaped_input_never_reaches_the_response_or_logs(http: TestClient, query: str) -> None:
    with structlog.testing.capture_logs() as logs:
        response = http.get(f"/admin/requests?{query}", headers=ADMIN)

    assert response.status_code == 400
    captured = response.text + str(dict(response.headers)) + str(logs)
    assert PII_EMAIL not in captured and PII_SSN not in captured
