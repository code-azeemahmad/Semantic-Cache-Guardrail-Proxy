"""Async engine and session factory, built once in the app lifespan.

Short timeouts: auth falls back to the Redis key cache when Postgres is slow or down
(docs/failure-modes.md FM-3), so a dead database must fail fast, not hang requests.
"""

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

CONNECT_TIMEOUT_S = 2.0
COMMAND_TIMEOUT_S = 2.0
POOL_SIZE = 5
MAX_OVERFLOW = 5


def build_engine(url: str) -> AsyncEngine:
    return create_async_engine(
        url,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_pre_ping=True,
        pool_timeout=CONNECT_TIMEOUT_S,
        connect_args={"timeout": CONNECT_TIMEOUT_S, "command_timeout": COMMAND_TIMEOUT_S},
    )


def build_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
