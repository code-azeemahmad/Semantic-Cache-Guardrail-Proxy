"""RedisKeyCache: `apikey:{hash}` → stamped JSON envelope kept for an hour (ADR-017); writes
from Postgres reads are compare-and-set on the read time; bad values are misses; outages
raise."""

import json

import fakeredis
import pytest

from gateway.auth.freshness import AUTH_CACHE_STALE_S
from gateway.auth.key_cache import RedisKeyCache, cache_key
from gateway.auth.lookup import KeyRecord, StoreUnavailableError
from gateway.auth.read_through import Cached
from tests.fakes.auth import TEST_ISSUED, TEST_KEY_ID, TEST_TENANT_ID

HASH = TEST_ISSUED.key_hash
RECORD = KeyRecord(tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=False)
REVOKED = RECORD.model_copy(update={"revoked": True})
T0 = 1_765_000_000_000  # epoch ms


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def redis(server: fakeredis.FakeServer) -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)


def test_key_layout_matches_database_md() -> None:
    assert cache_key(HASH) == f"apikey:{HASH}"


async def test_put_then_get_round_trips_with_the_stale_ttl(
    redis: fakeredis.FakeAsyncRedis,
) -> None:
    cache = RedisKeyCache(redis)
    await cache.put(HASH, RECORD, T0)

    assert await cache.get(HASH) == Cached(RECORD, T0)
    assert AUTH_CACHE_STALE_S - 5 <= await redis.ttl(f"apikey:{HASH}") <= AUTH_CACHE_STALE_S


async def test_stored_value_is_the_documented_envelope(redis: fakeredis.FakeAsyncRedis) -> None:
    await RedisKeyCache(redis).put(HASH, RECORD, T0)
    raw = await redis.get(f"apikey:{HASH}")
    assert raw is not None

    envelope = json.loads(raw)

    assert set(envelope) == {"fetched_at_ms", "value"}
    assert envelope["fetched_at_ms"] == T0
    assert KeyRecord.model_validate(envelope["value"]) == RECORD
    assert set(envelope["value"]) == {"tenant_id", "key_id", "revoked"}


async def test_put_never_replaces_a_newer_entry(redis: fakeredis.FakeAsyncRedis) -> None:
    """A write-back from a read that started before the revocation must lose."""
    cache = RedisKeyCache(redis)
    await cache.store_revoked(HASH, RECORD, T0 + 10)

    await cache.put(HASH, RECORD, T0)  # older read
    await cache.put(HASH, RECORD, T0 + 10)  # same instant: the stored entry wins ties

    assert await cache.get(HASH) == Cached(REVOKED, T0 + 10)


async def test_put_replaces_an_older_entry(redis: fakeredis.FakeAsyncRedis) -> None:
    """A stale entry is refreshed by a newer Postgres read."""
    cache = RedisKeyCache(redis)
    await cache.put(HASH, RECORD, T0)

    await cache.put(HASH, REVOKED, T0 + 1)

    assert await cache.get(HASH) == Cached(REVOKED, T0 + 1)


async def test_put_replaces_an_entry_that_is_not_an_envelope(
    redis: fakeredis.FakeAsyncRedis,
) -> None:
    """A pre-ADR-017 bare record has no stamp: it is replaced, never trusted."""
    await redis.set(f"apikey:{HASH}", RECORD.model_dump_json(), ex=300)

    await RedisKeyCache(redis).put(HASH, REVOKED, T0)

    assert await RedisKeyCache(redis).get(HASH) == Cached(REVOKED, T0)


async def test_store_revoked_overwrites_an_active_entry(redis: fakeredis.FakeAsyncRedis) -> None:
    """The revoke route must win over a cached active record, even one stamped later."""
    cache = RedisKeyCache(redis)
    await cache.put(HASH, RECORD, T0 + 50)

    await cache.store_revoked(HASH, RECORD, T0)

    assert await cache.get(HASH) == Cached(REVOKED, T0)
    assert AUTH_CACHE_STALE_S - 5 <= await redis.ttl(f"apikey:{HASH}") <= AUTH_CACHE_STALE_S


async def test_store_revoked_outage_raises(
    server: fakeredis.FakeServer, redis: fakeredis.FakeAsyncRedis
) -> None:
    server.connected = False
    with pytest.raises(StoreUnavailableError):
        await RedisKeyCache(redis).store_revoked(HASH, RECORD, T0)


async def test_missing_is_none(redis: fakeredis.FakeAsyncRedis) -> None:
    assert await RedisKeyCache(redis).get(HASH) is None


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        '["x"]',
        RECORD.model_dump_json(),  # pre-ADR-017 layout: bare record
        json.dumps({"fetched_at_ms": T0}),
        json.dumps({"fetched_at_ms": T0, "value": {"tenant_id": 1}}),
        json.dumps({"fetched_at_ms": "1", "value": RECORD.model_dump(mode="json")}),
        json.dumps({"fetched_at_ms": True, "value": RECORD.model_dump(mode="json")}),
        json.dumps({"fetched_at_ms": -1, "value": RECORD.model_dump(mode="json")}),
        json.dumps({"fetched_at_ms": T0, "value": RECORD.model_dump(mode="json"), "x": 1}),
    ],
)
async def test_invalid_value_is_a_miss_and_is_deleted(
    redis: fakeredis.FakeAsyncRedis, raw: str
) -> None:
    await redis.set(f"apikey:{HASH}", raw)

    assert await RedisKeyCache(redis).get(HASH) is None
    assert await redis.exists(f"apikey:{HASH}") == 0


async def test_an_invalid_value_replaced_meanwhile_is_not_deleted(
    redis: fakeredis.FakeAsyncRedis,
) -> None:
    """The compare-and-delete: an admin write landing between the read and the delete stays."""
    cache = RedisKeyCache(redis)
    await redis.set(f"apikey:{HASH}", "not json")
    await cache.store_revoked(HASH, RECORD, T0)

    await cache._delete_if_unchanged(f"apikey:{HASH}", "not json")

    assert await cache.get(HASH) == Cached(REVOKED, T0)


async def test_outage_raises_store_unavailable(
    server: fakeredis.FakeServer, redis: fakeredis.FakeAsyncRedis
) -> None:
    server.connected = False
    cache = RedisKeyCache(redis)
    with pytest.raises(StoreUnavailableError):
        await cache.get(HASH)
    with pytest.raises(StoreUnavailableError):
        await cache.put(HASH, RECORD, T0)
