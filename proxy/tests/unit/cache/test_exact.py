"""ExactCache: `exact:{tenant}:{ns}:{digest}` JSON with a TTL; bad values are misses."""

import json
import uuid

import fakeredis
import pytest
from pydantic import ValidationError

from gateway.cache.exact import CachedAnswer, CachedUsage, CacheUnavailableError, ExactCache
from gateway.cache.keys import exact_key

TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
OTHER_TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000bb")
DIGEST = "a" * 64
TTL_S = 3600
ANSWER = CachedAnswer(
    answer="Paris.",
    model="gemma2:2b",
    usage=CachedUsage(prompt_tokens=12, completion_tokens=3),
    created_at=1_765_000_000,
)


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def redis(server: fakeredis.FakeServer) -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)


@pytest.fixture
def cache(redis: fakeredis.FakeAsyncRedis) -> ExactCache:
    return ExactCache(redis)


async def test_miss_on_an_empty_cache(cache: ExactCache) -> None:
    assert await cache.get(TENANT, 1, DIGEST) is None


async def test_put_then_get_round_trips_with_the_tenant_ttl(
    cache: ExactCache, redis: fakeredis.FakeAsyncRedis
) -> None:
    await cache.put(TENANT, 1, DIGEST, ANSWER, TTL_S)

    assert await cache.get(TENANT, 1, DIGEST) == ANSWER
    assert TTL_S - 5 <= await redis.ttl(exact_key(TENANT, 1, DIGEST)) <= TTL_S


async def test_stored_value_is_the_documented_json(
    cache: ExactCache, redis: fakeredis.FakeAsyncRedis
) -> None:
    await cache.put(TENANT, 1, DIGEST, ANSWER, TTL_S)

    raw = await redis.get(f"exact:{TENANT}:1:{DIGEST}")
    assert raw is not None
    assert json.loads(raw) == {
        "answer": "Paris.",
        "model": "gemma2:2b",
        "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        "created_at": 1_765_000_000,
    }


async def test_another_namespace_misses_so_a_bump_flushes(cache: ExactCache) -> None:
    await cache.put(TENANT, 1, DIGEST, ANSWER, TTL_S)

    assert await cache.get(TENANT, 2, DIGEST) is None


async def test_another_tenant_never_sees_the_entry(cache: ExactCache) -> None:
    await cache.put(TENANT, 1, DIGEST, ANSWER, TTL_S)

    assert await cache.get(OTHER_TENANT, 1, DIGEST) is None


async def test_a_second_write_replaces_the_entry_for_refresh(cache: ExactCache) -> None:
    newer = ANSWER.model_copy(update={"answer": "Paris, France.", "created_at": 1_765_000_100})
    await cache.put(TENANT, 1, DIGEST, ANSWER, TTL_S)

    await cache.put(TENANT, 1, DIGEST, newer, TTL_S)

    assert await cache.get(TENANT, 1, DIGEST) == newer


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"answer": "x"}',
        '{"answer": "", "model": "m", "usage": {"prompt_tokens": 1, "completion_tokens": 1},'
        ' "created_at": 1}',
        '{"answer": "x", "model": "m", "usage": {"prompt_tokens": -1, "completion_tokens": 1},'
        ' "created_at": 1}',
        '{"answer": "x", "model": "m", "usage": {"prompt_tokens": 1, "completion_tokens": 1},'
        ' "created_at": 1, "prompt": "leaked"}',
    ],
    ids=["not-json", "not-object", "missing-fields", "empty-answer", "negative-usage", "extra"],
)
async def test_an_invalid_value_is_a_miss_and_is_deleted(
    cache: ExactCache, redis: fakeredis.FakeAsyncRedis, raw: str
) -> None:
    key = exact_key(TENANT, 1, DIGEST)
    await redis.set(key, raw, ex=TTL_S)

    assert await cache.get(TENANT, 1, DIGEST) is None
    assert await redis.exists(key) == 0


async def test_a_value_that_is_not_utf8_is_a_miss_and_is_deleted(
    cache: ExactCache, redis: fakeredis.FakeAsyncRedis, server: fakeredis.FakeServer
) -> None:
    key = exact_key(TENANT, 1, DIGEST)
    raw_redis = fakeredis.FakeAsyncRedis(server=server)  # bytes in, like a foreign writer
    await raw_redis.set(key, b"\xff\xfe not utf-8", ex=TTL_S)

    assert await cache.get(TENANT, 1, DIGEST) is None
    assert await redis.exists(key) == 0


@pytest.mark.parametrize("ttl_s", [0, -1])
async def test_a_non_positive_ttl_is_refused(cache: ExactCache, ttl_s: int) -> None:
    with pytest.raises(ValueError, match="ttl"):
        await cache.put(TENANT, 1, DIGEST, ANSWER, ttl_s)


async def test_keys_are_validated_before_touching_redis(cache: ExactCache) -> None:
    with pytest.raises(ValueError, match="namespace"):
        await cache.get(TENANT, 0, DIGEST)
    with pytest.raises(ValueError, match="digest"):
        await cache.put(TENANT, 1, "not-a-digest", ANSWER, TTL_S)


def test_an_empty_answer_cannot_be_built() -> None:
    with pytest.raises(ValidationError):
        CachedAnswer.model_validate({**ANSWER.model_dump(), "answer": ""})


async def test_get_raises_cache_unavailable_when_redis_is_down(
    cache: ExactCache, server: fakeredis.FakeServer
) -> None:
    server.connected = False

    with pytest.raises(CacheUnavailableError):
        await cache.get(TENANT, 1, DIGEST)


async def test_put_raises_cache_unavailable_when_redis_is_down(
    cache: ExactCache, server: fakeredis.FakeServer
) -> None:
    server.connected = False

    with pytest.raises(CacheUnavailableError):
        await cache.put(TENANT, 1, DIGEST, ANSWER, TTL_S)


async def test_unavailable_error_names_no_key_or_digest(
    cache: ExactCache, server: fakeredis.FakeServer
) -> None:
    server.connected = False

    with pytest.raises(CacheUnavailableError) as caught:
        await cache.get(TENANT, 1, DIGEST)

    assert DIGEST not in str(caught.value)
    assert str(TENANT) not in str(caught.value)
