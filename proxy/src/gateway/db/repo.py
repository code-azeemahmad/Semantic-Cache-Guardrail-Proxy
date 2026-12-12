"""Queries. Functions take a session. Lookups on the request path return plain values; admin
functions return ORM rows loaded with expire_on_commit=False (read-only to callers)."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.db.models import ApiKey, Policy, RequestLog, Tenant
from gateway.db.request_row import RequestRow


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


POLICY_FIELDS = tuple(
    c.name for c in Policy.__table__.columns if c.name not in {"tenant_id", "updated_at"}
)


async def find_tenant_state(
    session: AsyncSession, tenant_id: uuid.UUID
) -> tuple[str, int, dict[str, Any]] | None:
    """(status, cache_ns, policy values) for one tenant; None if the tenant or its policy
    is missing."""
    columns = [getattr(Policy, name) for name in POLICY_FIELDS]
    row = (
        await session.execute(
            select(Tenant.status, Tenant.cache_ns, *columns)
            .join(Policy, Policy.tenant_id == Tenant.id)
            .where(Tenant.id == tenant_id)
        )
    ).one_or_none()
    if row is None:
        return None
    values = row._mapping
    return (
        values["status"],
        values["cache_ns"],
        {name: values[name] for name in POLICY_FIELDS},
    )


# ---------- admin (docs/api.md section 2) ----------


TENANT_NAME_CONSTRAINT = "uq_tenants_name"


class DuplicateNameError(Exception):
    """A tenant with this name already exists."""


async def create_tenant_with_policy(session: AsyncSession, name: str) -> Tenant:
    """Tenant and its default policy in one transaction: a tenant never exists without one."""
    tenant = Tenant(name=name)
    session.add(tenant)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        if TENANT_NAME_CONSTRAINT in str(exc.orig):  # constraint name only, never values
            raise DuplicateNameError from None
        raise
    session.add(Policy(tenant_id=tenant.id))
    await session.commit()
    await session.refresh(tenant)
    return tenant


async def find_tenant_by_name(session: AsyncSession, name: str) -> Tenant | None:
    return await session.scalar(select(Tenant).where(Tenant.name == name))


async def list_tenants(session: AsyncSession, limit: int) -> list[Tenant]:
    rows = await session.scalars(select(Tenant).order_by(Tenant.created_at, Tenant.id).limit(limit))
    return list(rows)


async def set_tenant_status(
    session: AsyncSession, tenant_id: uuid.UUID, status: str
) -> Tenant | None:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return None
    tenant.status = status
    await session.commit()
    await session.refresh(tenant)
    return tenant


async def increment_cache_ns(session: AsyncSession, tenant_id: uuid.UUID) -> Tenant | None:
    """Flush: `SET cache_ns = cache_ns + 1` in one statement (atomic under concurrent flushes;
    never sets a value, docs/database.md). None if the tenant does not exist."""
    tenant = await session.scalar(
        update(Tenant)
        .where(Tenant.id == tenant_id)
        .values(cache_ns=Tenant.cache_ns + 1)
        .returning(Tenant)
        .execution_options(populate_existing=True)
    )
    await session.commit()
    return tenant


async def create_api_key(
    session: AsyncSession, tenant_id: uuid.UUID, name: str, key_hash: str, prefix: str
) -> ApiKey | None:
    """None if the tenant does not exist (checked under the same transaction)."""
    # populate_existing: always ask the database, never a copy already in this session
    if await session.get(Tenant, tenant_id, populate_existing=True) is None:
        return None
    key = ApiKey(tenant_id=tenant_id, name=name, key_hash=key_hash, prefix=prefix)
    session.add(key)
    await session.commit()
    await session.refresh(key)
    return key


@dataclass(frozen=True, slots=True)
class RevokedKey:
    key_id: uuid.UUID
    tenant_id: uuid.UUID
    key_hash: str
    name: str
    prefix: str
    created_at: datetime
    revoked_at: datetime


async def revoke_api_key(session: AsyncSession, key_id: uuid.UUID) -> RevokedKey | None:
    """Set revoked_at once (idempotent: a second call keeps the first time)."""
    row = (
        await session.execute(
            update(ApiKey)
            .where(ApiKey.id == key_id)
            .values(revoked_at=func.coalesce(ApiKey.revoked_at, func.now()))
            .returning(
                ApiKey.id,
                ApiKey.tenant_id,
                ApiKey.key_hash,
                ApiKey.name,
                ApiKey.prefix,
                ApiKey.created_at,
                ApiKey.revoked_at,
            )
        )
    ).one_or_none()
    await session.commit()
    if row is None:
        return None
    return RevokedKey(
        key_id=row.id,
        tenant_id=row.tenant_id,
        key_hash=row.key_hash,
        name=row.name,
        prefix=row.prefix,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
    )


async def get_policy(session: AsyncSession, tenant_id: uuid.UUID) -> Policy | None:
    return await session.get(Policy, tenant_id)


async def replace_policy(
    session: AsyncSession, tenant_id: uuid.UUID, values: dict[str, Any]
) -> Policy | None:
    policy = await session.get(Policy, tenant_id)
    if policy is None:
        return None
    for field, value in values.items():
        setattr(policy, field, value)
    policy.updated_at = func.now()
    await session.commit()
    await session.refresh(policy)
    return policy


async def insert_request_rows(session: AsyncSession, rows: Sequence[RequestRow]) -> None:
    """Append request-log rows; a request ID already stored is skipped (a resent batch)."""
    if not rows:
        return
    statement = pg_insert(RequestLog).on_conflict_do_nothing(index_elements=["request_id"])
    await session.execute(statement, [row.as_insert() for row in rows])


async def prune_requests_batch(session: AsyncSession, cutoff: datetime, limit: int) -> int:
    """Delete up to `limit` request-log rows created before `cutoff` (uses
    `ix_requests_created_at`); returns how many. The caller commits each batch, so a long
    prune never holds one big transaction or lock."""
    if cutoff.tzinfo is None or limit < 1:
        raise ValueError("cutoff must be timezone-aware and limit positive")
    oldest = (
        select(RequestLog.id).where(RequestLog.created_at < cutoff).limit(limit).scalar_subquery()
    )
    result = await session.execute(delete(RequestLog).where(RequestLog.id.in_(oldest)))
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
