"""Postgres key directory: the source of truth behind the Redis key cache."""

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.auth.errors import StoreUnavailableError
from gateway.auth.lookup import KeyRecord
from gateway.db.repo import find_api_key_by_hash


class PostgresKeyDirectory:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def find(self, key_hash: str) -> KeyRecord | None:
        try:
            async with self._sessions() as session:
                row = await find_api_key_by_hash(session, key_hash)
        except (SQLAlchemyError, OSError) as exc:  # OSError covers refused/timeout connects
            raise StoreUnavailableError from exc
        if row is None:
            return None
        return KeyRecord(
            tenant_id=row.tenant_id, key_id=row.key_id, revoked=row.revoked_at is not None
        )
