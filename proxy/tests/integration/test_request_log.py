"""Request-log writer against Postgres 16 (T7.2): rows land, a resent batch adds nothing, the
0003 values are accepted, and a dead database never slows `enqueue`."""

import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from gateway.db.log_writer import RequestLogWriter, postgres_sink
from gateway.db.request_row import RequestRow
from gateway.db.session import build_engine, build_sessionmaker

BASE = RequestRow(
    request_id=uuid.UUID(int=0),
    client_request_id=None,
    tenant_id=uuid.uuid4(),
    api_key_id=uuid.uuid4(),
    created_at=datetime(2026, 12, 12, 9, 0, tzinfo=UTC),
    model_requested="default",
    model_used="gemma2:2b",
    cache_status="miss",
    similarity=None,
    status_code=200,
    outcome="ok",
    stream=True,
    latency_ms=812,
    ttft_ms=140,
    queue_wait_ms=3,
    tokens_in=9,
    tokens_out=20,
    guardrail_flags={"pii": "redact"},
    error_code=None,
)


def rows(count: int) -> list[RequestRow]:
    return [replace(BASE, request_id=uuid.uuid4()) for _ in range(count)]


async def test_rows_land_and_a_resent_batch_adds_nothing(engine: AsyncEngine) -> None:
    sink = postgres_sink(async_sessionmaker(engine, expire_on_commit=False))
    batch = rows(3)
    await sink(batch)
    await sink(batch)  # an uncertain failure resends the same rows
    async with engine.connect() as conn:
        stored = (await conn.execute(text("SELECT * FROM requests ORDER BY id"))).mappings().all()
    assert [r["request_id"] for r in stored] == [r.request_id for r in batch]
    first = stored[0]
    assert first["created_at"] == BASE.created_at
    assert first["guardrail_flags"] == {"pii": "redact"}
    assert (first["ttft_ms"], first["tokens_out"], first["cache_status"]) == (140, 20, "miss")


async def test_the_0003_values_are_accepted(engine: AsyncEngine) -> None:
    sink = postgres_sink(async_sessionmaker(engine, expire_on_commit=False))
    early = replace(BASE, request_id=uuid.uuid4(), cache_status=None, outcome="rate_limited")
    bug = replace(BASE, request_id=uuid.uuid4(), status_code=500, outcome="error")
    bad = replace(BASE, request_id=uuid.uuid4(), outcome="invalid_request", status_code=400)
    await sink([early, bug, bad])
    async with engine.connect() as conn:
        count = (await conn.execute(text("SELECT count(*) FROM requests"))).scalar_one()
    assert count == 3


async def test_the_writer_drains_into_postgres(engine: AsyncEngine, database_url: str) -> None:
    app_engine = build_engine(database_url)
    writer = RequestLogWriter(postgres_sink(build_sessionmaker(app_engine)), interval_s=0.05)
    writer.start()
    for row in rows(250):
        writer.enqueue(row)
    await writer.close()
    await app_engine.dispose()
    async with engine.connect() as conn:
        count = (await conn.execute(text("SELECT count(*) FROM requests"))).scalar_one()
    assert count == 250


async def test_a_dead_database_never_slows_enqueue() -> None:
    dead = create_async_engine("postgresql+asyncpg://u:p@127.0.0.1:1/none")
    writer = RequestLogWriter(postgres_sink(build_sessionmaker(dead)), interval_s=0.05)
    writer.start()
    started = time.perf_counter()
    for row in rows(2000):
        writer.enqueue(row)
    elapsed = time.perf_counter() - started
    await writer.close()
    await dead.dispose()
    assert elapsed < 0.5  # no I/O on the request path
