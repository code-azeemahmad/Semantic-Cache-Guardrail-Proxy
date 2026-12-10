"""RedisKeyCache: `apikey:{hash}` JSON with a TTL; bad values are misses; outages raise."""

import fakeredis
import pytest

from gateway.auth.key_cache import RedisKeyCache, cache_key
from gateway.auth.lookup import KeyRecord, StoreUnavailableError
from tests.fakes.auth import TEST_ISSUED, TEST_KEY_ID, TEST_TENANT_ID

HASH = TEST_ISSUED.key_hash
RECORD = KeyRecord(tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=False)


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def redis(server: fakeredis.FakeServer) -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)


def test_key_layout_matches_database_md() -> None:
    assert cache_key(HASH) == f"apikey:{HASH}"


async def test_put_then_get_round_trips_with_ttl(redis: fakeredis.FakeAsyncRedis) -> None:
    cache = RedisKeyCache(redis)
    await cache.put(HASH, RECORD, 300)

    assert await cache.get(HASH) == RECORD
    assert 295 <= await redis.ttl(f"apikey:{HASH}") <= 300


async def test_stored_value_is_the_documented_json(redis: fakeredis.FakeAsyncRedis) -> None:
    await RedisKeyCache(redis).put(HASH, RECORD, 300)
    raw = await redis.get(f"apikey:{HASH}")
    assert raw is not None
    assert KeyRecord.model_validate_json(raw) == RECORD
    assert set(KeyRecord.model_validate_json(raw).model_dump()) == {
        "tenant_id",
        "key_id",
        "revoked",
    }


async def test_put_never_overwrites_an_existing_entry(redis: fakeredis.FakeAsyncRedis) -> None:
    """A write-back racing a revocation must not replace the revoked entry (SET NX)."""
    cache = RedisKeyCache(redis)
    revoked = RECORD.model_copy(update={"revoked": True})
    await cache.put(HASH, revoked, 300)

    await cache.put(HASH, RECORD, 300)

    assert await cache.get(HASH) == revoked


async def test_store_revoked_overwrites_an_active_entry(redis: fakeredis.FakeAsyncRedis) -> None:
    """The revoke route must win over a cached active record (no NX here)."""
    cache = RedisKeyCache(redis)
    await cache.put(HASH, RECORD, 300)

    await cache.store_revoked(HASH, RECORD, 300)

    stored = await cache.get(HASH)
    assert stored is not None and stored.revoked and stored.tenant_id == RECORD.tenant_id
    assert 295 <= await redis.ttl(f"apikey:{HASH}") <= 300


async def test_store_revoked_outage_raises(
    server: fakeredis.FakeServer, redis: fakeredis.FakeAsyncRedis
) -> None:
    server.connected = False
    with pytest.raises(StoreUnavailableError):
        await RedisKeyCache(redis).store_revoked(HASH, RECORD, 300)


async def test_missing_is_none(redis: fakeredis.FakeAsyncRedis) -> None:
    assert await RedisKeyCache(redis).get(HASH) is None


@pytest.mark.parametrize("raw", ["not json", "{}", '{"tenant_id": 1}', '["x"]'])
async def test_invalid_value_is_a_miss_and_is_deleted(
    redis: fakeredis.FakeAsyncRedis, raw: str
) -> None:
    await redis.set(f"apikey:{HASH}", raw)

    assert await RedisKeyCache(redis).get(HASH) is None
    assert await redis.exists(f"apikey:{HASH}") == 0


async def test_outage_raises_store_unavailable(
    server: fakeredis.FakeServer, redis: fakeredis.FakeAsyncRedis
) -> None:
    server.connected = False
    cache = RedisKeyCache(redis)
    with pytest.raises(StoreUnavailableError):
        await cache.get(HASH)
    with pytest.raises(StoreUnavailableError):
        await cache.put(HASH, RECORD, 300)
