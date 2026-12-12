"""Key lookup against real Redis 7 and Postgres 16 (testcontainers): cache fill and expiry,
fallbacks when either store is down, serving stale entries through a Postgres outage
(ADR-017), compare-and-set write-backs, revocation, unknown keys (docs/failure-modes.md)."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.api.errors import AuthenticationError, OverloadedError
from gateway.auth.freshness import AUTH_CACHE_FRESH_S, AUTH_CACHE_STALE_S
from gateway.auth.key_cache import RedisKeyCache, cache_key
from gateway.auth.key_directory import PostgresKeyDirectory
from gateway.auth.keys import IssuedKey, generate_key
from gateway.auth.lookup import Authenticator, KeyRecord, Principal
from gateway.auth.read_through import wall_clock_ms
from gateway.auth.tenant_state import TenantPolicy, TenantState
from gateway.auth.tenant_store import PostgresTenantDirectory, RedisTenantCache
from gateway.db.session import build_engine, build_sessionmaker
from tests.integration.conftest import new_tenant

pytestmark = pytest.mark.integration

PEPPER = "integration-pepper-0123456789abcdef-xyz"
DEAD_REDIS = "redis://127.0.0.1:1/0"
DEAD_POSTGRES = "postgresql+asyncpg://u:p@127.0.0.1:1/db"


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url, decode_responses=True)
    await client.flushdb()
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def directory_engine(engine: AsyncEngine, database_url: str) -> AsyncIterator[AsyncEngine]:
    """The gateway's own engine (build_engine settings) on the migrated database."""
    eng = build_engine(database_url)
    try:
        yield eng
    finally:
        await eng.dispose()


async def stored(redis: Redis, key: str) -> str:
    raw = await redis.get(key)
    assert isinstance(raw, str)
    return raw


async def cached_value(redis: Redis, key: str) -> Any:
    """The model inside the stamped envelope (docs/database.md section 2)."""
    envelope = json.loads(await stored(redis, key))
    assert set(envelope) == {"fetched_at_ms", "value"}
    return envelope["value"]


async def assert_kept_for_an_hour(redis: Redis, key: str) -> None:
    assert AUTH_CACHE_STALE_S - 5 <= await redis.ttl(key) <= AUTH_CACHE_STALE_S


def authenticator(
    redis: Redis, engine: AsyncEngine, clock_ms: Callable[[], int] = wall_clock_ms
) -> Authenticator:
    sessions = build_sessionmaker(engine)
    return Authenticator(
        pepper=PEPPER,
        cache=RedisKeyCache(redis),
        directory=PostgresKeyDirectory(sessions),
        tenant_cache=RedisTenantCache(redis),
        tenant_directory=PostgresTenantDirectory(sessions),
        clock_ms=clock_ms,
    )


async def issue(engine: AsyncEngine, name: str = "acme") -> tuple[IssuedKey, uuid.UUID, uuid.UUID]:
    tenant_id = await new_tenant(engine, name)
    issued = generate_key(PEPPER)
    async with engine.begin() as conn:
        key_id: uuid.UUID = (
            await conn.execute(
                text(
                    "INSERT INTO api_keys (tenant_id, key_hash, prefix, name)"
                    " VALUES (:t, :h, :p, 'ci') RETURNING id"
                ),
                {"t": tenant_id, "h": issued.key_hash, "p": issued.prefix},
            )
        ).scalar_one()
    return issued, tenant_id, key_id


async def test_known_key_resolves_and_is_cached(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    issued, tenant_id, key_id = await issue(engine)

    principal = await authenticator(redis, directory_engine).authenticate(
        f"Bearer {issued.plaintext}"
    )

    assert (principal.tenant_id, principal.key_id) == (tenant_id, key_id)
    assert isinstance(principal, Principal) and principal.policy.rpm == 60  # column default
    cached = KeyRecord.model_validate(await cached_value(redis, cache_key(issued.key_hash)))
    assert cached == KeyRecord(tenant_id=tenant_id, key_id=key_id, revoked=False)
    await assert_kept_for_an_hour(redis, cache_key(issued.key_hash))


async def test_two_tenants_never_resolve_to_each_other(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    a, tenant_a, _ = await issue(engine, "a")
    b, tenant_b, _ = await issue(engine, "b")
    auth = authenticator(redis, directory_engine)

    for _ in range(2):  # directory, then cache
        assert (await auth.authenticate(f"Bearer {a.plaintext}")).tenant_id == tenant_a
        assert (await auth.authenticate(f"Bearer {b.plaintext}")).tenant_id == tenant_b


async def test_postgres_down_serves_cached_keys(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    issued, tenant_id, _ = await issue(engine)
    await authenticator(redis, directory_engine).authenticate(f"Bearer {issued.plaintext}")
    dead = build_engine(DEAD_POSTGRES)
    try:
        principal = await authenticator(redis, dead).authenticate(f"Bearer {issued.plaintext}")
        assert principal.tenant_id == tenant_id
        with pytest.raises(OverloadedError):  # uncached key cannot be checked: 503, not 401
            await authenticator(redis, dead).authenticate(
                f"Bearer {generate_key(PEPPER).plaintext}"
            )
    finally:
        await dead.dispose()


async def test_redis_down_falls_back_to_postgres(
    engine: AsyncEngine, directory_engine: AsyncEngine
) -> None:
    issued, tenant_id, _ = await issue(engine)
    dead = Redis.from_url(DEAD_REDIS, decode_responses=True, socket_connect_timeout=0.5)
    try:
        principal = await authenticator(dead, directory_engine).authenticate(
            f"Bearer {issued.plaintext}"
        )
    finally:
        await dead.aclose()
    assert principal.tenant_id == tenant_id


async def test_both_down_is_503(engine: AsyncEngine) -> None:
    issued, _, _ = await issue(engine)
    dead_redis = Redis.from_url(DEAD_REDIS, decode_responses=True, socket_connect_timeout=0.5)
    dead_pg = build_engine(DEAD_POSTGRES)
    try:
        with pytest.raises(OverloadedError):
            await authenticator(dead_redis, dead_pg).authenticate(f"Bearer {issued.plaintext}")
    finally:
        await dead_redis.aclose()
        await dead_pg.dispose()


async def test_revocation_applies_once_the_cache_entry_is_gone(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    """T2.4's revoke route sets revoked_at AND deletes apikey:{hash}; both are needed."""
    issued, _, key_id = await issue(engine)
    auth = authenticator(redis, directory_engine)
    await auth.authenticate(f"Bearer {issued.plaintext}")
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": key_id}
        )

    await auth.authenticate(f"Bearer {issued.plaintext}")  # still cached: valid up to 300 s
    await redis.delete(cache_key(issued.key_hash))
    with pytest.raises(AuthenticationError):
        await auth.authenticate(f"Bearer {issued.plaintext}")
    assert KeyRecord.model_validate(await cached_value(redis, cache_key(issued.key_hash))).revoked


async def test_stale_write_back_cannot_undo_a_revoked_cache_entry(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    """Race: a lookup read Postgres before the revocation, the revoke route then wrote the
    revoked record, and the stale write-back lands last. The revocation must win."""
    issued, tenant_id, key_id = await issue(engine)
    cache = RedisKeyCache(redis)
    read_started = wall_clock_ms()
    record = KeyRecord(tenant_id=tenant_id, key_id=key_id, revoked=False)
    await cache.store_revoked(issued.key_hash, record, read_started + 1)

    await cache.put(issued.key_hash, record, read_started)

    with pytest.raises(AuthenticationError):
        await authenticator(redis, directory_engine).authenticate(f"Bearer {issued.plaintext}")


async def test_unknown_key_is_401_and_leaves_no_cache_entry(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    unknown = generate_key(PEPPER)
    with pytest.raises(AuthenticationError):
        await authenticator(redis, directory_engine).authenticate(f"Bearer {unknown.plaintext}")
    assert await redis.exists(cache_key(unknown.key_hash)) == 0


async def test_tenant_state_is_read_from_postgres_and_cached(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    issued, tenant_id, _ = await issue(engine)

    principal = await authenticator(redis, directory_engine).authenticate(
        f"Bearer {issued.plaintext}"
    )

    cached = TenantState.model_validate(await cached_value(redis, f"tenant:{tenant_id}"))
    assert cached.status == "active" and cached.policy == principal.policy
    assert isinstance(cached.policy, TenantPolicy) and cached.policy.pii_mode == "redact"
    await assert_kept_for_an_hour(redis, f"tenant:{tenant_id}")


async def test_missing_policy_row_fails_closed(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    """No code defaults stand in for a missing policy: 401, and nothing cached."""
    issued, tenant_id, _ = await issue(engine)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM policies WHERE tenant_id = :t"), {"t": tenant_id})

    with pytest.raises(AuthenticationError):
        await authenticator(redis, directory_engine).authenticate(f"Bearer {issued.plaintext}")
    assert await redis.exists(f"tenant:{tenant_id}") == 0


async def test_postgres_down_serves_cached_tenant_state_only(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    issued, tenant_id, _ = await issue(engine)
    await authenticator(redis, directory_engine).authenticate(f"Bearer {issued.plaintext}")
    dead = build_engine(DEAD_POSTGRES)
    try:
        assert (
            await authenticator(redis, dead).authenticate(f"Bearer {issued.plaintext}")
        ).tenant_id == tenant_id
        await redis.delete(f"tenant:{tenant_id}")
        with pytest.raises(OverloadedError):  # key cached, tenant state not: 503
            await authenticator(redis, dead).authenticate(f"Bearer {issued.plaintext}")
    finally:
        await dead.dispose()


async def test_postgres_down_past_the_fresh_window_still_authenticates_a_known_key(
    engine: AsyncEngine, directory_engine: AsyncEngine, redis: Redis
) -> None:
    """The T7.8 limit (503 once an entry passed 300 s mid-outage) is gone: stale is served."""
    issued, tenant_id, _ = await issue(engine)
    await authenticator(redis, directory_engine).authenticate(f"Bearer {issued.plaintext}")
    later = wall_clock_ms() + (AUTH_CACHE_FRESH_S + 600) * 1000  # 15 min on
    dead = build_engine(DEAD_POSTGRES)
    try:
        principal = await authenticator(redis, dead, lambda: later).authenticate(
            f"Bearer {issued.plaintext}"
        )
    finally:
        await dead.dispose()

    assert principal.tenant_id == tenant_id


async def test_racing_write_backs_never_move_the_stamp_back(redis: Redis) -> None:
    """Compare-and-set under real WATCH/MULTI: a put that collides with another is dropped,
    so the stamp only ever increases, and a read older than the stored entry never lands."""
    cache = RedisKeyCache(redis)
    record = KeyRecord(tenant_id=uuid.uuid4(), key_id=uuid.uuid4(), revoked=False)
    revoked = record.model_copy(update={"revoked": True})
    t0 = wall_clock_ms()

    await asyncio.gather(*(cache.put("race", record, t0 + n) for n in range(1, 51)))
    first = await cache.get("race")
    await cache.put("race", revoked, t0)  # older than anything stored

    assert first is not None and t0 + 1 <= first.fetched_at_ms <= t0 + 50
    assert await cache.get("race") == first
