"""Alembic environment (async, asyncpg).

URL source, in order: `sqlalchemy.url` set on the Config (tests), else DATABASE_URL via
gateway.config. A caller may also pass an open connection in `config.attributes["connection"]`.
The URL is never logged.
"""

import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from gateway.config import get_settings
from gateway.db.models import Base

config = context.config
target_metadata = Base.metadata


def database_url() -> str:
    explicit = config.get_main_option("sqlalchemy.url")
    if explicit:
        return explicit
    url = get_settings().database_url
    if url is None:
        raise SystemExit("DATABASE_URL is not set (postgresql+asyncpg://...); see .env.example")
    return url.get_secret_value()


def configure(connection: Connection | None = None, url: str | None = None) -> None:
    context.configure(
        connection=connection,
        url=url,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        literal_binds=connection is None,
    )


def run_migrations_offline() -> None:
    configure(url=database_url())
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(database_url(), poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    shared = config.attributes.get("connection")
    if shared is None:
        asyncio.run(run_async_migrations())
    else:
        do_run_migrations(shared)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
