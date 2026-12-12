"""Redis tenant cache (`tenant:{tenant_id}`) and the Postgres directory behind it (ADR-009)."""

import uuid

from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.auth.errors import DirectoryDataError, StoreUnavailableError
from gateway.auth.redis_json import RedisJsonCache
from gateway.auth.tenant_state import TenantState
from gateway.db.repo import find_tenant_state

TENANT_CACHE_PREFIX = "tenant:"


class RedisTenantCache(RedisJsonCache[TenantState]):
    def __init__(self, redis: "Redis") -> None:
        super().__init__(redis, prefix=TENANT_CACHE_PREFIX, model=TenantState)


class PostgresTenantDirectory:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def find(self, key: str) -> TenantState | None:
        """None when the tenant or its policy row is missing: the caller fails closed."""
        try:
            tenant_id = uuid.UUID(key)
        except ValueError:
            return None
        try:
            async with self._sessions() as session:
                row = await find_tenant_state(session, tenant_id)
        except (SQLAlchemyError, OSError) as exc:
            raise StoreUnavailableError from exc
        if row is None:
            return None
        status, cache_ns, policy = row
        try:
            return TenantState.model_validate(
                {"status": status, "cache_ns": cache_ns, "policy": policy}
            )
        except ValidationError as exc:  # a row the gateway cannot read is not a usable policy
            raise DirectoryDataError from exc
