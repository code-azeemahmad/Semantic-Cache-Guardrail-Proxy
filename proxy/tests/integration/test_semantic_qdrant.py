"""T5.2 against a real Qdrant v1.20.3 (testcontainers): collection settings, payload indexes,
768-dimension vectors, tenant isolation and real server errors."""

import random
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from qdrant_client import AsyncQdrantClient, models

from gateway.cache.exact import CachedUsage
from gateway.cache.keys import CacheKey
from gateway.cache.semantic import (
    COLLECTION,
    HNSW_PAYLOAD_M,
    CollectionMismatchError,
    SemanticCache,
    SemanticCacheUnavailableError,
    SemanticEntry,
)
from tests.fakes.mock_ollama import EMBED_DIM, embedding

pytestmark = pytest.mark.integration

NOW = 1_800_000_000
TTL = 3600
SYSTEM = "a" * 64
PARAMS = "b" * 64
MODEL = "chat-model"


def vec(text: str) -> tuple[float, ...]:
    return tuple(embedding("search_query: " + text))


def entry(prompt: str, answer: str) -> SemanticEntry:
    return SemanticEntry(
        prompt_norm=prompt,
        answer=answer,
        model=MODEL,
        usage=CachedUsage(prompt_tokens=9, completion_tokens=2),
        created_at=NOW,
        embedding_model="embed-model",
    )


def key(n: int = 1, system_hash: str = SYSTEM) -> CacheKey:
    return CacheKey(digest=f"{n:064x}", system_hash=system_hash, params_hash=PARAMS)


@pytest.fixture
async def client(qdrant_url: str) -> AsyncIterator[AsyncQdrantClient]:
    qdrant = AsyncQdrantClient(url=qdrant_url, check_compatibility=False)
    await qdrant.delete_collection(COLLECTION)  # every test starts from an empty server
    yield qdrant
    await qdrant.close()


@pytest.fixture
async def cache(client: AsyncQdrantClient) -> SemanticCache:
    store = SemanticCache(client, dim=EMBED_DIM)
    await store.ensure_collection()
    return store


async def search(
    cache: SemanticCache, tenant: uuid.UUID, text: str, system_hash: str = SYSTEM, **kw: Any
) -> list[Any]:
    fields: dict[str, Any] = {"vector": vec(text), "threshold": 0.9, "now": NOW}
    fields.update(kw)
    return await cache.search(tenant, 1, model=MODEL, key=key(0, system_hash), **fields)


async def test_collection_is_cosine_with_tenant_partitioned_hnsw(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    info = await client.get_collection(COLLECTION)

    vectors = info.config.params.vectors
    assert isinstance(vectors, models.VectorParams)
    assert (vectors.size, vectors.distance) == (EMBED_DIM, models.Distance.COSINE)
    assert info.config.hnsw_config.m == 0
    assert info.config.hnsw_config.payload_m == HNSW_PAYLOAD_M


async def test_payload_indexes_exist_with_tenant_flag(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    schema = (await client.get_collection(COLLECTION)).payload_schema

    assert set(schema) == {"tenant_id", "ns", "model", "system_hash", "params_hash", "expires_at"}
    tenant = schema["tenant_id"]
    assert tenant.data_type == models.PayloadSchemaType.KEYWORD
    assert isinstance(tenant.params, models.KeywordIndexParams)
    assert tenant.params.is_tenant is True
    for field in ("model", "system_hash", "params_hash"):
        assert schema[field].data_type == models.PayloadSchemaType.KEYWORD
    for field in ("ns", "expires_at"):
        assert schema[field].data_type == models.PayloadSchemaType.INTEGER


async def test_ensure_collection_twice_keeps_points_and_indexes(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    tenant = uuid.uuid4()
    await cache.upsert(tenant, 1, key(1), entry("q", "a"), vec("q"), now=NOW, ttl_s=TTL)

    await SemanticCache(client, dim=EMBED_DIM).ensure_collection()

    assert len(await search(cache, tenant, "q")) == 1
    assert len((await client.get_collection(COLLECTION)).payload_schema) == 6


async def test_existing_collection_of_another_dimension_is_refused(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    with pytest.raises(CollectionMismatchError):
        await SemanticCache(client, dim=EMBED_DIM // 2).ensure_collection()


async def test_round_trip_with_768_dimension_vectors(cache: SemanticCache) -> None:
    tenant = uuid.uuid4()
    prompt = "what is the refund window"
    await cache.upsert(tenant, 1, key(1), entry(prompt, "30 days"), vec(prompt), now=NOW, ttl_s=TTL)

    [hit] = await search(cache, tenant, prompt)

    assert hit.answer == "30 days"
    assert hit.score == pytest.approx(1.0, abs=1e-5)


async def test_no_tenant_reads_another_tenants_points(cache: SemanticCache) -> None:
    rng = random.Random(5)  # noqa: S311 - reproducible test prompts, not security
    tenants = [uuid.uuid4() for _ in range(3)]
    prompts = [f"question {rng.random()}" for _ in range(20)]
    for t_index, tenant in enumerate(tenants):
        for n, prompt in enumerate(prompts):
            answer = f"tenant {t_index} answer {n}"
            await cache.upsert(
                tenant, 1, key(n), entry(prompt, answer), vec(prompt), now=NOW, ttl_s=TTL
            )

    for t_index, tenant in enumerate(tenants):
        for prompt in prompts:
            found = await search(cache, tenant, prompt, threshold=0.0)
            assert found, "own entries are found"
            assert all(c.answer.startswith(f"tenant {t_index} ") for c in found)
    assert await search(cache, uuid.uuid4(), prompts[0], threshold=0.0) == []


async def test_empty_system_hash_and_expiry_on_a_real_server(cache: SemanticCache) -> None:
    tenant = uuid.uuid4()
    await cache.upsert(
        tenant, 1, key(1, system_hash=""), entry("q", "a"), vec("q"), now=NOW, ttl_s=1
    )

    assert len(await search(cache, tenant, "q", system_hash="")) == 1
    assert await search(cache, tenant, "q", system_hash=SYSTEM) == []
    assert await search(cache, tenant, "q", system_hash="", now=NOW + 1) == []


async def test_unreachable_qdrant_is_unavailable_quickly() -> None:
    store = SemanticCache.from_url("http://127.0.0.1:9", dim=EMBED_DIM)  # discard port
    started = time.perf_counter()
    try:
        with pytest.raises(SemanticCacheUnavailableError):
            await search(store, uuid.uuid4(), "q")
        with pytest.raises(SemanticCacheUnavailableError):
            await store.ensure_collection()
    finally:
        await store.close()

    assert time.perf_counter() - started < 5


async def test_missing_collection_is_unavailable_not_a_crash(client: AsyncQdrantClient) -> None:
    store = SemanticCache(client, dim=EMBED_DIM)  # ensure_collection never ran

    with pytest.raises(SemanticCacheUnavailableError):
        await search(store, uuid.uuid4(), "q")


async def test_other_tenants_identical_points_cannot_crowd_out_own_entry(
    cache: SemanticCache,
) -> None:
    # The scope is in the Qdrant query: B's five exact matches do not hide A's near match.
    other, own = uuid.uuid4(), uuid.uuid4()
    for n in range(5):
        await cache.upsert(
            other,
            1,
            key(n),
            entry("refund window", f"b{n}"),
            vec("refund window"),
            now=NOW,
            ttl_s=TTL,
        )
    await cache.upsert(
        own, 1, key(9), entry("refund window", "mine"), vec("refund window"), now=NOW, ttl_s=TTL
    )

    found = await search(cache, own, "refund window")

    assert [c.answer for c in found] == ["mine"]
