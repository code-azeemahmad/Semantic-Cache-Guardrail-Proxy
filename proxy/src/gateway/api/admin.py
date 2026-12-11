"""Admin API: tenants, keys, policies, cache flush (docs/api.md section 2).

`Authorization: Bearer <ADMIN_TOKEN>`, compared with hmac.compare_digest; with no ADMIN_TOKEN
configured every admin call is 401. Never routed through the public hostname (Phase 10).
Plaintext keys appear only in the key-creation response; logs carry IDs only.
"""

import asyncio
import hmac
import uuid
from collections.abc import Awaitable, Callable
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
from gateway.auth.errors import StoreUnavailableError
from gateway.auth.key_cache import RedisKeyCache
from gateway.auth.keys import generate_key
from gateway.auth.lookup import KEY_CACHE_TTL_S, KeyRecord
from gateway.auth.tenant_state import TENANT_STATE_TTL_S, tenant_key
from gateway.auth.tenant_store import PostgresTenantDirectory, RedisTenantCache
from gateway.config import Settings
from gateway.db import repo
from gateway.ratelimit.keys import budget_key, utc_day

BEARER_SCHEME = "Bearer "
MAX_TENANTS_LISTED = 1000
CACHE_WRITE_RETRY_AFTER_S = 5
CACHE_WRITE_ATTEMPTS = 3
CACHE_WRITE_BACKOFF_S = 0.2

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
    async with _tenant_state_lock(request):
        async with _sessions(request)() as session:
            tenant = await repo.set_tenant_status(session, tenant_id, body.status)
        if tenant is None:
            raise NotFoundError()
        await _refresh_tenant_cache(request, tenant_id)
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
    await _write_cache_or_503(
        lambda: cache.store_revoked(key_hash, record, KEY_CACHE_TTL_S),
        event="admin_revoke_cache_unavailable",
        log_fields={"key_id": str(record.key_id)},
        message="key revoked in the database but the key cache was not updated; retry: "
        "the key may stay valid for up to 300 seconds until this call succeeds",
    )


def _tenant_state_lock(request: Request) -> asyncio.Lock:
    """One lock for every tenant-state write (commit, re-read, cache overwrite), so a delayed
    refresh can never put an older committed state over a newer one, e.g. resurrect `active`
    after a suspension. One process (ADR-001) and rare admin writes make one lock enough.
    Created on first use (no await in between), bound to the app's event loop."""
    lock = getattr(request.app.state, "tenant_state_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        request.app.state.tenant_state_lock = lock
    return lock


STALE_TENANT_STATE_MESSAGE = (
    "tenant saved in the database but the tenant cache could not be refreshed; retry: "
    "the old status and policy may apply for up to 300 seconds until this call succeeds"
)
STALE_CACHE_NS_MESSAGE = (
    "cache flushed in the database but the tenant cache could not be refreshed; retry: "
    "cached answers from before the flush may be served for up to 300 seconds until this "
    "call succeeds"
)


async def _refresh_tenant_cache(
    request: Request, tenant_id: uuid.UUID, message: str = STALE_TENANT_STATE_MESSAGE
) -> None:
    """After the Postgres commit, overwrite `tenant:{id}` with the committed state, so the
    change applies on the next request (ADR-009). Re-read rather than built from the request
    body, so status and policy in the cache always come from one committed row pair."""
    cache = RedisTenantCache(_redis(request))
    directory = PostgresTenantDirectory(_sessions(request))
    key = tenant_key(tenant_id)

    async def write() -> None:
        try:
            state = await directory.find(key)
        except StoreUnavailableError:  # Postgres, not Redis: say so in the logs
            logger.warning("admin_tenant_directory_unavailable", tenant_id=str(tenant_id))
            raise
        if state is None:  # policy row gone: drop the entry, the request path fails closed
            await cache.delete(key)
        else:
            await cache.overwrite(key, state, TENANT_STATE_TTL_S)

    await _write_cache_or_503(
        write,
        event="admin_tenant_cache_unavailable",
        log_fields={"tenant_id": str(tenant_id)},
        message=message,
    )


async def _write_cache_or_503(
    write: Callable[[], Awaitable[None]],
    *,
    event: str,
    log_fields: dict[str, str],
    message: str,
) -> None:
    """A few quick attempts; then 503, because the stale cache entry may live up to 300 s.
    The admin calls that use this are idempotent, so the client retries."""
    for attempt in range(1, CACHE_WRITE_ATTEMPTS + 1):
        try:
            await write()
            return
        except StoreUnavailableError:
            logger.warning(event, attempt=attempt, **log_fields)
            if attempt < CACHE_WRITE_ATTEMPTS:
                await asyncio.sleep(CACHE_WRITE_BACKOFF_S * attempt)
    raise OverloadedError(message, retry_after_s=CACHE_WRITE_RETRY_AFTER_S)


@router.get("/tenants/{tenant_id}/policy")
async def get_policy(request: Request, tenant_id: uuid.UUID) -> PolicyOut:
    async with _sessions(request)() as session:
        policy = await repo.get_policy(session, tenant_id)
    if policy is None:
        raise NotFoundError()
    return PolicyOut.model_validate(policy)


@router.put("/tenants/{tenant_id}/policy")
async def replace_policy(request: Request, tenant_id: uuid.UUID, body: PolicyIn) -> PolicyOut:
    async with _tenant_state_lock(request):
        async with _sessions(request)() as session:
            policy = await repo.replace_policy(session, tenant_id, body.model_dump())
        if policy is None:
            raise NotFoundError()
        await _refresh_tenant_cache(request, tenant_id)
    logger.info("admin_policy_replaced", tenant_id=str(tenant_id))
    return PolicyOut.model_validate(policy)


@router.post("/tenants/{tenant_id}/cache/flush")
async def flush_cache(request: Request, tenant_id: uuid.UUID) -> TenantOut:
    """Increment `cache_ns`, then overwrite `tenant:{id}` under the tenant-state lock: the
    request path reads `cache_ns` from that entry, so without the overwrite the old answers
    would keep being served until it expires (300 s). Old `exact:` entries are left to their
    TTL; nothing reads them under the new namespace. A retry after a 503 flushes again."""
    async with _tenant_state_lock(request):
        async with _sessions(request)() as session:
            tenant = await repo.increment_cache_ns(session, tenant_id)
        if tenant is None:
            raise NotFoundError()
        await _refresh_tenant_cache(request, tenant_id, STALE_CACHE_NS_MESSAGE)
    logger.info("admin_cache_flushed", tenant_id=str(tenant_id), cache_ns=tenant.cache_ns)
    return TenantOut.model_validate(tenant)
