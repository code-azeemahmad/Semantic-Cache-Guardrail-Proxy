"""Shared integration fixtures: one Postgres 16 container per session (testcontainers),
migrated per test. Skipped, not failed, when Docker is unavailable."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

POSTGRES_IMAGE = "postgres:16.16"  # same tag as deploy/compose.yaml
REDIS_IMAGE = "redis:7.4.12"  # same tag as deploy/compose.yaml
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    try:
        from testcontainers.community.postgres import PostgresContainer

        container = PostgresContainer(POSTGRES_IMAGE, driver="asyncpg")
        container.start()
    except Exception as exc:  # noqa: BLE001 - any Docker failure means "cannot run here"
        pytest.skip(f"Docker/Postgres unavailable: {type(exc).__name__}")
    try:
        yield container.get_connection_url()
    finally:
        container.stop()


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    try:
        from testcontainers.community.redis import RedisContainer

        container = RedisContainer(REDIS_IMAGE)
        container.start()
    except Exception as exc:  # noqa: BLE001 - any Docker failure means "cannot run here"
        pytest.skip(f"Docker/Redis unavailable: {type(exc).__name__}")
    try:
        host = container.get_container_host_ip()
        yield f"redis://{host}:{container.get_exposed_port(6379)}/0"
    finally:
        container.stop()


def alembic_config(url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    cfg = alembic_config(database_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    eng = create_async_engine(database_url)
    try:
        yield eng
    finally:
        await eng.dispose()
        await asyncio.to_thread(command.downgrade, cfg, "base")


async def new_tenant(eng: AsyncEngine, name: str = "acme") -> uuid.UUID:
    async with eng.begin() as conn:
        tenant_id: uuid.UUID = (
            await conn.execute(
                text("INSERT INTO tenants (name) VALUES (:n) RETURNING id"), {"n": name}
            )
        ).scalar_one()
        await conn.execute(text("INSERT INTO policies (tenant_id) VALUES (:t)"), {"t": tenant_id})
    return tenant_id
