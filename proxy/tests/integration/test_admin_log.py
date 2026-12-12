"""GET /admin/requests and /admin/stats on Postgres 16 (T7.6): keyset pages across equal
timestamps, filters, exact percentiles, guardrail counts from jsonb, tenant scoping."""

import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from gateway.config import Settings
from gateway.db import repo
from gateway.db.request_row import RequestRow
from gateway.main import create_app
from tests.fakes.auth import TEST_ADMIN_TOKEN, TEST_PEPPER

pytestmark = pytest.mark.integration

ADMIN = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
ACME, OTHER = uuid.UUID(int=0xA1), uuid.UUID(int=0xB2)
ROW = RequestRow(
    request_id=uuid.UUID(int=0),
    client_request_id=None,
    tenant_id=ACME,
    api_key_id=uuid.UUID(int=0xC3),
    created_at=T0,
    model_requested="default",
    model_used="gemma2:2b",
    cache_status="miss",
    similarity=None,
    status_code=200,
    outcome="ok",
    stream=False,
    latency_ms=1000,
    ttft_ms=None,
    queue_wait_ms=0,
    tokens_in=10,
    tokens_out=20,
    guardrail_flags={},
    error_code=None,
)


def row(minute: int, **changes: Any) -> RequestRow:
    return replace(
        ROW, request_id=uuid.uuid4(), created_at=T0 + timedelta(minutes=minute), **changes
    )


async def seed(engine: AsyncEngine, rows: list[RequestRow]) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        await repo.insert_request_rows(session, rows)
        await session.commit()


@pytest.fixture
async def http(engine: AsyncEngine, database_url: str, redis_url: str) -> AsyncIterator[Any]:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url=database_url,
        redis_url=redis_url,
        api_key_pepper=TEST_PEPPER,
        admin_token=TEST_ADMIN_TOKEN,
    )
    application: FastAPI = create_app(settings)
    async with application.router.lifespan_context(application):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://gw"
        ) as client:
            yield client


async def get(http: httpx.AsyncClient, path: str, **params: Any) -> dict[str, Any]:
    response = await http.get(path, params=params, headers=ADMIN)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body: dict[str, Any] = response.json()
    return body


async def test_pages_walk_every_row_newest_first_across_equal_timestamps(
    engine: AsyncEngine, http: httpx.AsyncClient
) -> None:
    rows = [row(m) for m in (0, 1, 1, 1, 2, 3, 3)]  # ties: the row id breaks them
    await seed(engine, rows)

    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = await get(http, "/admin/requests", **params)
        seen += [item["request_id"] for item in page["data"]]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert pages == 4
    assert len(seen) == len(set(seen)) == len(rows)
    times = [r.created_at for r in rows]
    by_id = {str(r.request_id): r.created_at for r in rows}
    assert [by_id[s] for s in seen] == sorted(times, reverse=True)


async def test_a_row_has_every_logged_field_and_no_internal_id(
    engine: AsyncEngine, http: httpx.AsyncClient
) -> None:
    stored = row(0, guardrail_flags={"pii": "redact"}, ttft_ms=140, stream=True)
    await seed(engine, [stored])

    (item,) = (await get(http, "/admin/requests"))["data"]

    assert "id" not in item
    assert item["request_id"] == str(stored.request_id)
    assert item["guardrail_flags"] == {"pii": "redact"}
    assert (item["ttft_ms"], item["stream"], item["cache_status"]) == (140, True, "miss")
    assert datetime.fromisoformat(item["created_at"]) == stored.created_at


async def test_filters_combine(engine: AsyncEngine, http: httpx.AsyncClient) -> None:
    await seed(
        engine,
        [
            row(0),
            row(1, tenant_id=OTHER),
            row(2, cache_status=None, outcome="rate_limited", status_code=429),
            row(3, cache_status="hit_l1", model_used=None),
            row(10),
        ],
    )

    async def count(**params: Any) -> int:
        return len((await get(http, "/admin/requests", **params))["data"])

    assert await count() == 5
    assert await count(tenant_id=str(ACME)) == 4
    assert await count(tenant_id=str(OTHER)) == 1
    assert await count(cache_status="none") == 1
    assert await count(outcome="rate_limited") == 1
    assert await count(cache_status="hit_l1", tenant_id=str(OTHER)) == 0
    window = {
        "since": (T0 + timedelta(minutes=1)).isoformat(),
        "until": (T0 + timedelta(minutes=3)).isoformat(),
    }
    assert await count(**window) == 2  # since inclusive, until exclusive


async def test_stats_match_the_rows(engine: AsyncEngine, http: httpx.AsyncClient) -> None:
    misses = [row(m, latency_ms=ms) for m, ms in enumerate((100, 200, 300, 400, 500))]
    hits = [
        row(10, cache_status="hit_l1", model_used=None, latency_ms=5),
        row(11, cache_status="hit_l2", model_used=None, latency_ms=50, similarity=0.93),
    ]
    limited = row(12, cache_status=None, outcome="rate_limited", status_code=429, latency_ms=2)
    flagged = [
        row(13, guardrail_flags={"pii": "redact", "prompt_injection": "flag"}),
        row(14, guardrail_flags={"pii": "redact"}),
    ]
    other_tenant = row(
        15, tenant_id=OTHER, cache_status="hit_l1", latency_ms=7, guardrail_flags={"pii": "block"}
    )
    await seed(engine, [*misses, *hits, limited, *flagged, other_tenant])
    window = {"since": T0.isoformat(), "until": (T0 + timedelta(hours=1)).isoformat()}

    stats = await get(http, "/admin/stats", tenant_id=str(ACME), **window)

    assert stats["requests"] == 10
    assert stats["by_outcome"] == {"ok": 9, "rate_limited": 1}
    assert stats["by_cache_status"] == {"miss": 7, "hit_l1": 1, "hit_l2": 1, "none": 1}
    assert stats["hit_rate"] == pytest.approx(2 / 9)
    assert stats["hit_rate_by_layer"] == {"l1": pytest.approx(1 / 9), "l2": pytest.approx(1 / 9)}
    miss = stats["latency_ms"]["miss"]  # 100, 200, 300, 400, 500, 1000, 1000
    assert (miss["count"], miss["p50_ms"]) == (7, 400.0)
    assert miss["p95_ms"] == pytest.approx(1000.0)
    assert stats["latency_ms"]["none"]["p50_ms"] == 2.0
    assert stats["guardrails"] == [
        {"category": "pii", "action": "redact", "count": 2},
        {"category": "prompt_injection", "action": "flag", "count": 1},
    ]
    assert (stats["tokens_in"], stats["tokens_out"]) == (100, 200)

    everyone = await get(http, "/admin/stats", **window)
    assert everyone["requests"] == 11 and everyone["tenant_id"] is None
    assert {"category": "pii", "action": "block", "count": 1} in everyone["guardrails"]


async def test_stats_default_window_excludes_old_rows(
    engine: AsyncEngine, http: httpx.AsyncClient
) -> None:
    now = datetime.now(UTC)
    await seed(
        engine,
        [
            replace(ROW, request_id=uuid.uuid4(), created_at=now - timedelta(hours=1)),
            replace(ROW, request_id=uuid.uuid4(), created_at=now - timedelta(hours=25)),
        ],
    )

    stats = await get(http, "/admin/stats")

    assert stats["requests"] == 1
    since, until = (datetime.fromisoformat(stats[k]) for k in ("since", "until"))
    assert until - since == timedelta(hours=24)


async def test_an_empty_window_has_no_rates(http: httpx.AsyncClient) -> None:
    stats = await get(http, "/admin/stats")

    assert stats["requests"] == 0
    assert stats["hit_rate"] is None and stats["latency_ms"] == {} and stats["guardrails"] == []
