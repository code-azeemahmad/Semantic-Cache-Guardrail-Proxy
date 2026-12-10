"""Admin API: tenants, keys, policies (docs/api.md section 2).

`Authorization: Bearer <ADMIN_TOKEN>`, compared with hmac.compare_digest; with no ADMIN_TOKEN
configured every admin call is 401. Never routed through the public hostname (Phase 10).
Plaintext keys appear only in the key-creation response; logs carry IDs only.
"""

import asyncio
import hmac
import uuid
from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, Depends, Request, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.api.admin_schemas import (
    KeyCreate,
    KeyCreated,
    KeyOut,
    PolicyIn,
    PolicyOut,
    TenantCreate,
    TenantList,
    TenantOut,
    TenantStatusUpdate,
    TenantUsage,
)
from gateway.api.errors import (
    AuthenticationError,
    ConflictError,
    NotFoundError,
    OverloadedError,
)
from gateway.auth.key_cache import RedisKeyCache
from gateway.auth.keys import generate_key
from gateway.auth.lookup import KEY_CACHE_TTL_S, KeyRecord, StoreUnavailableError
from gateway.config import Settings
from gateway.db import repo
from gateway.ratelimit.keys import budget_key, utc_day

BEARER_SCHEME = "Bearer "
MAX_TENANTS_LISTED = 1000
REVOKE_RETRY_AFTER_S = 5
REVOKE_CACHE_ATTEMPTS = 3
REVOKE_CACHE_BACKOFF_S = 0.2

logger = structlog.get_logger(__name__)


def _settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("app settings missing: build the app with create_app()")
    return settings


def _sessions(request: Request) -> async_sessionmaker[AsyncSession]:
    sessions = getattr(request.app.state, "sessions", None)
    if not isinstance(sessions, async_sessionmaker):
        raise RuntimeError("database sessions missing: the app lifespan has not started")
    return sessions


def _redis(request: Request) -> Redis:
    redis = getattr(request.app.state, "redis", None)
    if not isinstance(redis, Redis):
        raise RuntimeError("redis client missing: the app lifespan has not started")
    return redis


async def require_admin(request: Request) -> None:
    expected = _settings(request).admin_token
    if expected is None:
        logger.warning("admin_disabled")
        raise AuthenticationError()
    values = request.headers.getlist("authorization")
    given = values[0][len(BEARER_SCHEME) :] if len(values) == 1 else ""
    valid_shape = len(values) == 1 and values[0].startswith(BEARER_SCHEME)
    # Compare even for a bad shape, so timing does not reveal which check failed.
    matches = hmac.compare_digest(given.encode(), expected.get_secret_value().encode())
    if not (valid_shape and matches):
        logger.info("admin_rejected")
        raise AuthenticationError()


def no_store(response: Response) -> None:
    """Admin responses (one carries a plaintext key) must not be kept by any cache."""
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin), Depends(no_store)])


@router.post("/tenants", status_code=201)
async def create_tenant(request: Request, body: TenantCreate) -> TenantOut:
    async with _sessions(request)() as session:
        try:
            tenant = await repo.create_tenant_with_policy(session, body.name)
        except repo.DuplicateNameError:
            raise ConflictError("a tenant with this name already exists") from None
    logger.info("admin_tenant_created", tenant_id=str(tenant.id))
    return TenantOut.model_validate(tenant)


@router.get("/tenants")
async def list_tenants(request: Request) -> TenantList:
    async with _sessions(request)() as session:
        tenants = await repo.list_tenants(session, MAX_TENANTS_LISTED)
    usage = await _tokens_today(_redis(request), [t.id for t in tenants])
    return TenantList(
        data=[
            TenantUsage(**TenantOut.model_validate(t).model_dump(), tokens_today=usage.get(t.id))
            for t in tenants
        ]
    )


async def _tokens_today(redis: Redis, tenant_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Today's (UTC) budget counters; empty when Redis is down (shown as null)."""
    if not tenant_ids:
        return {}
    day = utc_day(datetime.now(UTC))
    try:
        values = await redis.mget([budget_key(t, day) for t in tenant_ids])
    except (RedisError, OSError):
        logger.warning("tenant_usage_unavailable")
        return {}
    return {t: int(v) if v is not None else 0 for t, v in zip(tenant_ids, values, strict=True)}


@router.patch("/tenants/{tenant_id}")
async def update_tenant_status(
    request: Request, tenant_id: uuid.UUID, body: TenantStatusUpdate
) -> TenantOut:
    async with _sessions(request)() as session:
        tenant = await repo.set_tenant_status(session, tenant_id, body.status)
    if tenant is None:
        raise NotFoundError()
    logger.info("admin_tenant_status_changed", tenant_id=str(tenant_id), outcome=body.status)
    return TenantOut.model_validate(tenant)


@router.post("/tenants/{tenant_id}/keys", status_code=201)
async def create_key(request: Request, tenant_id: uuid.UUID, body: KeyCreate) -> KeyCreated:
    pepper = _settings(request).api_key_pepper
    if pepper is None:  # the lifespan refuses to start without it; belt and braces
        raise RuntimeError("API_KEY_PEPPER is not set")
    issued = generate_key(pepper.get_secret_value())
    async with _sessions(request)() as session:
        key = await repo.create_api_key(
            session, tenant_id, body.name, issued.key_hash, issued.prefix
        )
    if key is None:
        raise NotFoundError()
    logger.info("admin_key_created", tenant_id=str(tenant_id), key_id=str(key.id))
    return KeyCreated(
        id=key.id,
        tenant_id=key.tenant_id,
        name=key.name,
        prefix=key.prefix,
        created_at=key.created_at,
        revoked_at=key.revoked_at,
        key=issued.plaintext,
    )


@router.delete("/keys/{key_id}")
async def revoke_key(request: Request, key_id: uuid.UUID) -> KeyOut:
    """Postgres first (source of truth), then overwrite the Redis entry with a revoked record
    so the key stops working now. If Redis cannot be written, 503: the call is idempotent and
    must be retried, because a cached active entry could otherwise live up to 300 s."""
    async with _sessions(request)() as session:
        revoked = await repo.revoke_api_key(session, key_id)
    if revoked is None:
        raise NotFoundError()
    record = KeyRecord(tenant_id=revoked.tenant_id, key_id=revoked.key_id, revoked=True)
    await _store_revoked(RedisKeyCache(_redis(request)), revoked.key_hash, record)
    logger.info("admin_key_revoked", tenant_id=str(revoked.tenant_id), key_id=str(key_id))
    return KeyOut(
        id=revoked.key_id,
        tenant_id=revoked.tenant_id,
        name=revoked.name,
        prefix=revoked.prefix,
        created_at=revoked.created_at,
        revoked_at=revoked.revoked_at,
    )


async def _store_revoked(cache: RedisKeyCache, key_hash: str, record: KeyRecord) -> None:
    """A few quick attempts; then 503, because a cached active entry may live up to 300 s."""
    for attempt in range(1, REVOKE_CACHE_ATTEMPTS + 1):
        try:
            await cache.store_revoked(key_hash, record, KEY_CACHE_TTL_S)
            return
        except StoreUnavailableError:
            logger.warning(
                "admin_revoke_cache_unavailable", key_id=str(record.key_id), attempt=attempt
            )
            if attempt < REVOKE_CACHE_ATTEMPTS:
                await asyncio.sleep(REVOKE_CACHE_BACKOFF_S * attempt)
    raise OverloadedError(
        "key revoked in the database but the key cache was not updated; retry: "
        "the key may stay valid for up to 300 seconds until this call succeeds",
        retry_after_s=REVOKE_RETRY_AFTER_S,
    )


@router.get("/tenants/{tenant_id}/policy")
async def get_policy(request: Request, tenant_id: uuid.UUID) -> PolicyOut:
    async with _sessions(request)() as session:
        policy = await repo.get_policy(session, tenant_id)
    if policy is None:
        raise NotFoundError()
    return PolicyOut.model_validate(policy)


@router.put("/tenants/{tenant_id}/policy")
async def replace_policy(request: Request, tenant_id: uuid.UUID, body: PolicyIn) -> PolicyOut:
    async with _sessions(request)() as session:
        policy = await repo.replace_policy(session, tenant_id, body.model_dump())
    if policy is None:
        raise NotFoundError()
    logger.info("admin_policy_replaced", tenant_id=str(tenant_id))
    return PolicyOut.model_validate(policy)
