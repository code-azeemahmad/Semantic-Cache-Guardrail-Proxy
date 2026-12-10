"""PostgresKeyDirectory without a database: an unreachable server is StoreUnavailableError,
quickly. Behavior against real Postgres: tests/integration/test_auth_stores.py."""

import time

import pytest

from gateway.auth.key_directory import PostgresKeyDirectory
from gateway.auth.lookup import StoreUnavailableError
from gateway.db.session import CONNECT_TIMEOUT_S, build_engine, build_sessionmaker


async def test_unreachable_postgres_is_store_unavailable_within_the_connect_timeout() -> None:
    engine = build_engine("postgresql+asyncpg://u:p@127.0.0.1:1/db")  # nothing listens on 1
    directory = PostgresKeyDirectory(build_sessionmaker(engine))
    started = time.monotonic()
    try:
        with pytest.raises(StoreUnavailableError):
            await directory.find("a" * 64)
    finally:
        await engine.dispose()
    assert time.monotonic() - started < CONNECT_TIMEOUT_S + 1
