"""Auth through a Postgres outage: fresh, stale and missing entries (OD-11, ADR-017,
docs/failure-modes.md FM-3)."""

from dataclasses import dataclass

import fakeredis
import pytest
import structlog

from gateway.api.errors import AuthenticationError, OverloadedError, TenantSuspendedError
from gateway.auth.freshness import AUTH_CACHE_FRESH_S, DIRECTORY_RETRY_S
from gateway.auth.key_cache import RedisKeyCache
from gateway.auth.lookup import Authenticator, KeyRecord
from gateway.auth.tenant_store import RedisTenantCache
from tests.fakes.auth import (
    ACTIVE,
    TEST_ISSUED,
    TEST_KEY,
    TEST_KEY_ID,
    TEST_PEPPER,
    TEST_TENANT_ID,
    InMemoryKeyCache,
    InMemoryKeyDirectory,
    InMemoryTenantCache,
    InMemoryTenantDirectory,
    make_authenticator,
)

BEARER = f"Bearer {TEST_KEY}"
HASH = TEST_ISSUED.key_hash
TENANT = str(TEST_TENANT_ID)
T0 = 1_765_000_000_000
FRESH_MS = AUTH_CACHE_FRESH_S * 1000
RETRY_MS = DIRECTORY_RETRY_S * 1000


@dataclass
class Clock:
    now: int = T0

    def __call__(self) -> int:
        return self.now


@dataclass
class Stack:
    clock: Clock
    keys: InMemoryKeyCache
    key_rows: InMemoryKeyDirectory
    tenants: InMemoryTenantCache
    tenant_rows: InMemoryTenantDirectory
    auth: Authenticator

    def postgres(self, *, up: bool) -> None:
        self.key_rows.down = self.tenant_rows.down = not up


def stack() -> Stack:
    clock = Clock()
    keys, tenants = InMemoryKeyCache(clock_ms=clock), InMemoryTenantCache(clock_ms=clock)
    key_rows, tenant_rows = InMemoryKeyDirectory(), InMemoryTenantDirectory()
    key_rows.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    tenant_rows.add(TEST_TENANT_ID)
    auth = make_authenticator(keys, key_rows, tenants, tenant_rows, clock_ms=clock)
    return Stack(clock, keys, key_rows, tenants, tenant_rows, auth)


async def test_a_fresh_entry_is_served_without_postgres() -> None:
    s = stack()
    await s.auth.authenticate(BEARER)
    s.clock.now += FRESH_MS - 1

    await s.auth.authenticate(BEARER)

    assert (s.key_rows.finds, s.tenant_rows.finds) == (1, 1)


async def test_a_stale_entry_is_reread_and_restamped_while_postgres_is_up() -> None:
    s = stack()
    await s.auth.authenticate(BEARER)
    s.clock.now += FRESH_MS

    await s.auth.authenticate(BEARER)

    assert (s.key_rows.finds, s.tenant_rows.finds) == (2, 2)
    assert s.keys.stamps[HASH] == s.tenants.stamps[TENANT] == T0 + FRESH_MS


async def test_a_revocation_reaches_a_stale_entry_while_postgres_is_up() -> None:
    """The 300 s bound of FM-2b holds whenever Postgres can answer."""
    s = stack()
    await s.auth.authenticate(BEARER)
    s.key_rows.rows[HASH] = KeyRecord(tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=True)
    s.clock.now += FRESH_MS

    with pytest.raises(AuthenticationError):
        await s.auth.authenticate(BEARER)
    assert s.keys.entries[HASH].revoked


async def test_postgres_down_serves_a_stale_entry_and_logs_it() -> None:
    s = stack()
    await s.auth.authenticate(BEARER)
    s.postgres(up=False)
    s.clock.now += 50 * 60 * 1000  # 50 min: past fresh, inside the 1 h Redis expiry

    with structlog.testing.capture_logs() as logs:
        principal = await s.auth.authenticate(BEARER)

    assert principal.tenant_id == TEST_TENANT_ID
    stale = [log for log in logs if log["event"].endswith("_served_stale")]
    assert [log["event"] for log in stale] == ["key_served_stale", "tenant_served_stale"]
    assert all(log["age_s"] == 3000 for log in stale)
    assert all(set(log) == {"event", "log_level", "age_s"} for log in stale)  # nothing else


async def test_a_stale_suspension_is_still_enforced_while_postgres_is_down() -> None:
    s = stack()
    s.tenant_rows.add(TEST_TENANT_ID, ACTIVE.model_copy(update={"status": "suspended"}))
    with pytest.raises(TenantSuspendedError):
        await s.auth.authenticate(BEARER)
    s.postgres(up=False)
    s.clock.now += FRESH_MS * 2

    with pytest.raises(TenantSuspendedError):
        await s.auth.authenticate(BEARER)


async def test_postgres_down_and_nothing_cached_is_still_503() -> None:
    s = stack()
    s.postgres(up=False)

    with pytest.raises(OverloadedError):
        await s.auth.authenticate(BEARER)


async def test_after_a_failure_postgres_is_not_asked_again_for_the_retry_period() -> None:
    """A hung database would otherwise cost every request its connect timeout."""
    s = stack()
    await s.auth.authenticate(BEARER)
    s.postgres(up=False)
    s.clock.now += FRESH_MS
    await s.auth.authenticate(BEARER)  # one failed read, served stale
    finds = s.key_rows.finds

    s.clock.now += RETRY_MS - 1
    await s.auth.authenticate(BEARER)
    assert s.key_rows.finds == finds  # backing off: stale without asking

    s.postgres(up=True)
    s.clock.now += 1
    await s.auth.authenticate(BEARER)
    assert s.key_rows.finds == finds + 1
    assert s.keys.stamps[HASH] == s.clock.now  # refreshed: fresh again


async def test_the_backoff_never_turns_an_uncached_key_away_without_asking() -> None:
    s = stack()
    await s.auth.authenticate(BEARER)
    s.postgres(up=False)
    s.clock.now += FRESH_MS
    await s.auth.authenticate(BEARER)  # failure starts the backoff
    s.postgres(up=True)
    del s.keys.entries[HASH]

    await s.auth.authenticate(BEARER)  # no entry: Postgres is asked despite the backoff

    assert HASH in s.keys.entries


async def test_through_redis_an_outage_longer_than_5_minutes_keeps_a_known_key_working() -> None:
    """The T7.8 limit: a key whose entry passed 300 s during the outage got 503."""
    clock = Clock()
    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)
    key_rows, tenant_rows = InMemoryKeyDirectory(), InMemoryTenantDirectory()
    key_rows.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    tenant_rows.add(TEST_TENANT_ID)
    auth = Authenticator(
        pepper=TEST_PEPPER,
        cache=RedisKeyCache(redis),
        directory=key_rows,
        tenant_cache=RedisTenantCache(redis),
        tenant_directory=tenant_rows,
        clock_ms=clock,
    )
    await auth.authenticate(BEARER)
    key_rows.down = tenant_rows.down = True

    for minutes in (4, 6, 30, 59):
        clock.now = T0 + minutes * 60 * 1000
        assert (await auth.authenticate(BEARER)).tenant_id == TEST_TENANT_ID
