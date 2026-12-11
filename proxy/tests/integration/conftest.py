"""Shared integration fixtures: one Postgres 16 container per session (testcontainers),
migrated per test. Skipped, not failed, when Docker is unavailable."""

import asyncio
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

POSTGRES_IMAGE = "postgres:16.16"  # same tag as deploy/compose.yaml
REDIS_IMAGE = "redis:7.4.12"  # same tag as deploy/compose.yaml
QDRANT_IMAGE = "qdrant/qdrant:v1.20.3"  # same tag as deploy/compose.yaml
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
def redis_container() -> Iterator[Any]:
    try:
        from testcontainers.community.redis import RedisContainer

        container = RedisContainer(REDIS_IMAGE)
        container.start()
    except Exception as exc:  # noqa: BLE001 - any Docker failure means "cannot run here"
        pytest.skip(f"Docker/Redis unavailable: {type(exc).__name__}")
    try:
        yield container
    finally:
        container.stop()


@pytest.fixture(scope="session")
def qdrant_url() -> Iterator[str]:
    try:
        from testcontainers.community.qdrant import QdrantContainer

        container = QdrantContainer(QDRANT_IMAGE)
        container.start()
    except Exception as exc:  # noqa: BLE001 - any Docker failure means "cannot run here"
        pytest.skip(f"Docker/Qdrant unavailable: {type(exc).__name__}")
    try:
        yield f"http://{container.get_container_host_ip()}:{container.exposed_rest_port}"
    finally:
        container.stop()


@pytest.fixture(scope="session")
def redis_url(redis_container: Any) -> str:
    """Through Docker's published port (the port proxy: ~0.8 ms per round trip on WSL)."""
    host = redis_container.get_container_host_ip()
    return f"redis://{host}:{redis_container.get_exposed_port(6379)}/0"


@pytest.fixture(scope="session")
def redis_direct_url(redis_container: Any) -> str | None:
    """The container's bridge-network address, as a service on a Compose network reaches
    Redis; None where it is not routable from here (e.g. Docker Desktop on macOS)."""
    wrapped = redis_container.get_wrapped_container()
    wrapped.reload()  # attrs are a snapshot from before the container started
    networks = wrapped.attrs["NetworkSettings"].get("Networks") or {}
    ip = next((n["IPAddress"] for n in networks.values() if n.get("IPAddress")), None)
    if ip is None:
        return None
    try:
        socket.create_connection((ip, 6379), timeout=0.5).close()
    except OSError:
        return None
    return f"redis://{ip}:6379/0"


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
