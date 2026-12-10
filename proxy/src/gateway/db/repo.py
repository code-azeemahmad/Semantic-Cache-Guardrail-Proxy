"""Queries. Functions take a session and return plain values, never ORM objects."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.db.models import ApiKey


@dataclass(frozen=True, slots=True)
class ApiKeyRow:
    key_id: uuid.UUID
    tenant_id: uuid.UUID
    revoked_at: datetime | None


async def find_api_key_by_hash(session: AsyncSession, key_hash: str) -> ApiKeyRow | None:
    """Exact match on the UNIQUE key_hash: one row at most, never a prefix lookup."""
    row = (
        await session.execute(
            select(ApiKey.id, ApiKey.tenant_id, ApiKey.revoked_at).where(
                ApiKey.key_hash == key_hash
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return ApiKeyRow(key_id=row.id, tenant_id=row.tenant_id, revoked_at=row.revoked_at)
