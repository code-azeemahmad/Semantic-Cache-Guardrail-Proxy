"""Scheduler jobs against Postgres 16 and Qdrant v1.20.3 (T7.3)."""

import asyncio
import json
import os
import signal
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from qdrant_client import AsyncQdrantClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from gateway.cache.semantic import COLLECTION, SemanticCache
from gateway.config import Settings
from gateway.db.repo import insert_request_rows
from gateway.scheduler import run as scheduler
from tests.fakes.mock_ollama import EMBED_DIM
from tests.integration.test_request_log import BASE
from tests.integration.test_semantic_qdrant import entry, key, vec

pytestmark = pytest.mark.integration


async def test_prune_deletes_only_rows_older_than_thirty_days_in_batches(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler, "PRUNE_BATCH", 5)  # 12 old rows: three batches
    now = datetime.now(UTC)
    old = [
        replace(BASE, request_id=uuid.uuid4(), created_at=now - timedelta(days=40))
        for _ in range(12)
    ]
    recent = [
        replace(BASE, request_id=uuid.uuid4(), created_at=now - timedelta(days=29))
        for _ in range(3)
    ]
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        await insert_request_rows(session, [*old, *recent])
        await session.commit()

    assert await scheduler.prune_request_log(sessions, pause_s=0) == scheduler.JobResult(12)

    async with engine.connect() as conn:
        left = (await conn.execute(text("SELECT request_id FROM requests"))).scalars().all()
    assert set(left) == {r.request_id for r in recent}


@pytest.fixture
async def qdrant(qdrant_url: str) -> AsyncIterator[SemanticCache]:
    client = AsyncQdrantClient(url=qdrant_url, check_compatibility=False)
    await client.delete_collection(COLLECTION)
    cache = SemanticCache(client, dim=EMBED_DIM)
    await cache.ensure_collection()
    yield cache
    await client.close()


async def test_expire_deletes_points_whose_time_has_passed(qdrant: SemanticCache) -> None:
    now = int(time.time())
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    for n, (tenant, written, ttl) in enumerate(
        [(tenant_a, now - 100, 10), (tenant_b, now - 100, 10), (tenant_a, now, 3600)]
    ):
        await qdrant.upsert(
            tenant, 1, key(n), entry(f"q{n}", "a"), vec(f"q{n}"), now=written, ttl_s=ttl
        )

    assert await scheduler.expire_semantic(qdrant) == scheduler.JobResult(2)
    assert await scheduler.expire_semantic(qdrant) == scheduler.JobResult(0)


async def test_a_prune_over_its_budget_stops_between_batches_and_reports_more(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler, "PRUNE_BATCH", 5)
    old = datetime.now(UTC) - timedelta(days=40)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        await insert_request_rows(
            session, [replace(BASE, request_id=uuid.uuid4(), created_at=old) for _ in range(12)]
        )
        await session.commit()

    first = await scheduler.prune_request_log(sessions, budget_s=0, pause_s=0)
    rest = await scheduler.prune_request_log(sessions, pause_s=0)

    assert first == scheduler.JobResult(5, more=True)  # one committed batch, then stopped
    assert rest == scheduler.JobResult(7)


async def test_main_runs_both_jobs_and_stops_on_sigterm(
    engine: AsyncEngine,
    database_url: str,
    qdrant_url: str,
    qdrant: SemanticCache,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, database_url=database_url, qdrant_url=qdrant_url
    )
    task = asyncio.create_task(scheduler.main(settings))
    await asyncio.sleep(1.0)  # both jobs run once at start
    os.kill(os.getpid(), signal.SIGTERM)  # main's handler turns it into a clean stop
    async with asyncio.timeout(5):
        await task
    out = capsys.readouterr().out
    done = [json.loads(line) for line in out.splitlines() if "scheduler_job_done" in line]
    assert {event["job"] for event in done} == {"expire_semantic", "prune_request_log"}
    assert "scheduler_stopped" in out
