"""Postgres sessions for the admin routes: a database that is down or too slow (the pool's 2 s
command timeout) is a 503 `overloaded` with Retry-After, never a 500 (FM-3)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

import structlog
from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.api.errors import OverloadedError

DB_ERRORS: Final = (SQLAlchemyError, OSError, TimeoutError)
DB_UNAVAILABLE: Final = "database is temporarily unavailable"
DB_RETRY_AFTER_S: Final = 5

logger = structlog.get_logger(__name__)


def sessions(request: Request) -> async_sessionmaker[AsyncSession]:
    sessions = getattr(request.app.state, "sessions", None)
    if not isinstance(sessions, async_sessionmaker):
        raise RuntimeError("database sessions missing: the app lifespan has not started")
    return sessions


@asynccontextmanager
async def db_session(
    request: Request,
    *,
    message: str = DB_UNAVAILABLE,
    event: str = "admin_db_unavailable",
) -> AsyncIterator[AsyncSession]:
    """A session whose database errors, raised while connecting or by queries in the block,
    become a 503. Gateway errors raised in the block (404, 409) pass through unchanged."""
    try:
        async with sessions(request)() as session:
            yield session
    except DB_ERRORS as error:
        logger.warning(event, error_class=type(error).__name__)
        raise OverloadedError(message, retry_after_s=DB_RETRY_AFTER_S) from None
