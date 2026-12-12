"""T5.2: the L2 store (`cache/semantic.py`) against Qdrant's in-process local mode.

Local mode runs the same filters and cosine scoring, but ignores HNSW and index settings:
those, and a real server's errors, are covered by tests/integration/test_semantic_qdrant.py.
"""

import math
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from gateway.cache.exact import CachedUsage
from gateway.cache.keys import CacheKey, point_id
from gateway.cache.semantic import (
    COLLECTION,
    PAYLOAD_FIELDS,
    QDRANT_TIMEOUT_S,
    SEARCH_LIMIT,
    CollectionMismatchError,
    SemanticCache,
    SemanticCacheUnavailableError,
    SemanticEntry,
)

pytestmark = pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning")

DIM = 4
TENANT_A = uuid.UUID("00000000-0000-4000-8000-00000000000a")
TENANT_B = uuid.UUID("00000000-0000-4000-8000-00000000000b")
NOW = 1_800_000_000
TTL = 3600
THRESHOLD = 0.9
PROMPT = "what is the refund window for jane@example.com"
ANSWER = "thirty days, answer-canary-8812"
SYSTEM = "a" * 64
PARAMS = "b" * 64
MODEL = "chat-model"
VEC = (1.0, 0.0, 0.0, 0.0)


def digest(n: int) -> str:
    return f"{n:064x}"


def key(n: int = 1, system_hash: str = SYSTEM, params_hash: str = PARAMS) -> CacheKey:
    return CacheKey(digest=digest(n), system_hash=system_hash, params_hash=params_hash)


def entry(**overrides: Any) -> SemanticEntry:
    fields: dict[str, Any] = {
        "prompt_norm": PROMPT,
        "answer": ANSWER,
        "model": MODEL,
        "usage": CachedUsage(prompt_tokens=9, completion_tokens=2),
        "created_at": NOW,
        "embedding_model": "embed-model",
    }
    fields.update(overrides)
    return SemanticEntry(**fields)


@pytest.fixture
async def client() -> AsyncIterator[AsyncQdrantClient]:
    qdrant = AsyncQdrantClient(location=":memory:")
    yield qdrant
    await qdrant.close()


@pytest.fixture
async def cache(client: AsyncQdrantClient) -> SemanticCache:
    store = SemanticCache(client, dim=DIM)
    await store.ensure_collection()
    return store


async def put(
    cache: SemanticCache,
    tenant: uuid.UUID = TENANT_A,
    ns: int = 1,
    n: int = 1,
    vector: tuple[float, ...] = VEC,
    now: int = NOW,
    ttl_s: int = TTL,
    system_hash: str = SYSTEM,
    params_hash: str = PARAMS,
    **overrides: Any,
) -> uuid.UUID:
    k = key(n, system_hash, params_hash)
    return await cache.upsert(tenant, ns, k, entry(**overrides), vector, now=now, ttl_s=ttl_s)


async def find(
    cache: SemanticCache,
    tenant: uuid.UUID = TENANT_A,
    ns: int = 1,
    vector: tuple[float, ...] = VEC,
    now: int = NOW,
    threshold: float = THRESHOLD,
    model: str = MODEL,
    system_hash: str = SYSTEM,
    params_hash: str = PARAMS,
) -> list[Any]:
    k = key(0, system_hash, params_hash)
    return await cache.search(
        tenant, ns, model=model, key=k, vector=vector, now=now, threshold=threshold
    )


# ensure_collection


async def test_ensure_collection_creates_a_cosine_collection_of_the_dimension(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    info = await client.get_collection(COLLECTION)

    params = info.config.params.vectors
    assert isinstance(params, models.VectorParams)
    assert params.size == DIM
    assert params.distance == models.Distance.COSINE


async def test_ensure_collection_is_idempotent_and_keeps_points(cache: SemanticCache) -> None:
    await put(cache)

    await cache.ensure_collection()

    assert len(await find(cache)) == 1


async def test_existing_collection_of_another_dimension_is_refused(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    with pytest.raises(CollectionMismatchError) as caught:
        await SemanticCache(client, dim=DIM + 1).ensure_collection()

    assert str(DIM) in str(caught.value)


async def test_existing_collection_with_another_distance_is_refused(
    client: AsyncQdrantClient,
) -> None:
    await client.create_collection(
        COLLECTION, vectors_config=models.VectorParams(size=DIM, distance=models.Distance.DOT)
    )

    with pytest.raises(CollectionMismatchError):
        await SemanticCache(client, dim=DIM).ensure_collection()


async def test_existing_collection_with_named_vectors_is_refused(
    client: AsyncQdrantClient,
) -> None:
    named = {"v": models.VectorParams(size=DIM, distance=models.Distance.COSINE)}
    await client.create_collection(COLLECTION, vectors_config=named)

    with pytest.raises(CollectionMismatchError):
        await SemanticCache(client, dim=DIM).ensure_collection()


async def test_concurrent_creation_by_someone_else_is_accepted(client: AsyncQdrantClient) -> None:
    store = SemanticCache(client, dim=DIM)
    original = client.create_collection

    async def racing_create(*args: Any, **kwargs: Any) -> bool:
        await original(*args, **kwargs)  # another process wins the race
        raise UnexpectedResponse(409, "Conflict", b"already exists", httpx_headers())

    client.create_collection = racing_create  # type: ignore[method-assign]

    await store.ensure_collection()

    assert await client.collection_exists(COLLECTION)


# upsert and search


async def test_round_trip_returns_the_stored_answer_and_score(cache: SemanticCache) -> None:
    written = await put(cache)

    [candidate] = await find(cache)

    assert written == point_id(TENANT_A, 1, digest(1))
    assert candidate.point_id == written
    assert math.isclose(candidate.score, 1.0, rel_tol=1e-6)
    assert candidate.prompt_norm == PROMPT
    assert candidate.answer == ANSWER
    assert candidate.model == MODEL
    assert candidate.usage == CachedUsage(prompt_tokens=9, completion_tokens=2)
    assert candidate.created_at == NOW


async def test_payload_holds_exactly_the_documented_fields(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    written = await put(cache)

    [point] = await client.retrieve(COLLECTION, [str(written)], with_payload=True)

    assert point.payload is not None
    assert set(point.payload) == set(PAYLOAD_FIELDS)
    assert point.payload["tenant_id"] == str(TENANT_A)
    assert point.payload["ns"] == 1
    assert point.payload["expires_at"] == NOW + TTL
    assert point.payload["hit_count"] == 0
    assert point.payload["embedding_model"] == "embed-model"


async def test_other_tenant_never_sees_the_entry(cache: SemanticCache) -> None:
    await put(cache, tenant=TENANT_A)

    assert await find(cache, tenant=TENANT_B) == []
    assert len(await find(cache, tenant=TENANT_A)) == 1


async def test_same_digest_in_two_tenants_is_two_points(cache: SemanticCache) -> None:
    a = await put(cache, tenant=TENANT_A, answer="for A")
    b = await put(cache, tenant=TENANT_B, answer="for B")

    [hit_a] = await find(cache, tenant=TENANT_A)
    [hit_b] = await find(cache, tenant=TENANT_B)

    assert a != b
    assert (hit_a.answer, hit_b.answer) == ("for A", "for B")


async def test_old_namespace_is_not_returned_after_a_flush(cache: SemanticCache) -> None:
    await put(cache, ns=1)

    assert await find(cache, ns=2) == []


@pytest.mark.parametrize(
    "override",
    [{"model": "other-model"}, {"system_hash": "c" * 64}, {"params_hash": "d" * 64}],
    ids=["model", "system", "params"],
)
async def test_each_filter_field_must_match(cache: SemanticCache, override: dict[str, Any]) -> None:
    await put(cache)

    assert await find(cache, **override) == []


@pytest.mark.parametrize("offset", [0, 1, 10])
async def test_expired_entries_are_never_returned(cache: SemanticCache, offset: int) -> None:
    await put(cache, ttl_s=1)

    assert len(await find(cache, now=NOW)) == 1
    assert await find(cache, now=NOW + 1 + offset) == []


async def test_scores_below_the_threshold_are_not_candidates(cache: SemanticCache) -> None:
    await put(cache, vector=(1.0, 0.0, 0.0, 0.0))

    near = (0.95, math.sqrt(1 - 0.95**2), 0.0, 0.0)  # cosine 0.95
    far = (0.8, 0.6, 0.0, 0.0)  # cosine 0.80

    assert len(await find(cache, vector=near, threshold=0.9)) == 1
    assert await find(cache, vector=far, threshold=0.9) == []


async def test_at_most_three_candidates_best_first(cache: SemanticCache) -> None:
    angles = [0.0, 0.05, 0.1, 0.15, 0.2]
    for n, angle in enumerate(angles):
        await put(cache, n=n, vector=(math.cos(angle), math.sin(angle), 0.0, 0.0), answer=f"a{n}")

    found = await find(cache, threshold=0.5)

    assert SEARCH_LIMIT == 3
    assert [c.answer for c in found] == ["a0", "a1", "a2"]
    assert found[0].score >= found[1].score >= found[2].score


async def test_rewrite_overwrites_the_same_point(cache: SemanticCache) -> None:
    first = await put(cache, answer="old")
    second = await put(cache, answer="new", now=NOW + 5)

    found = await find(cache, threshold=0.5)

    assert first == second
    assert [c.answer for c in found] == ["new"]
    assert found[0].created_at == NOW


async def test_invalid_stored_payload_is_skipped_not_raised(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    await put(cache, n=1, answer="good")
    broken = {
        "tenant_id": str(TENANT_A),
        "ns": 1,
        "model": MODEL,
        "system_hash": SYSTEM,
        "params_hash": PARAMS,
        "expires_at": NOW + TTL,
        "answer": "",  # empty answers are never valid
    }
    await client.upsert(
        COLLECTION, [models.PointStruct(id=str(uuid.uuid4()), vector=list(VEC), payload=broken)]
    )

    found = await find(cache)

    assert [c.answer for c in found] == ["good"]


async def test_candidate_whose_payload_disagrees_with_the_query_is_dropped(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    # Defense in depth: even if the server returned another tenant's point, it is not used.
    await put(cache, tenant=TENANT_B)
    unfiltered = await client.query_points(COLLECTION, query=list(VEC), with_payload=True)
    assert len(unfiltered.points) == 1

    async def leaky_query(*args: Any, **kwargs: Any) -> Any:
        return unfiltered  # ignores the filter, as a broken server would

    client.query_points = leaky_query  # type: ignore[method-assign]

    assert await find(cache, tenant=TENANT_A) == []


# input validation


@pytest.mark.parametrize("tenant", [str(TENANT_A), None, 1])
async def test_tenant_must_be_a_uuid(cache: SemanticCache, tenant: Any) -> None:
    with pytest.raises(TypeError):
        await find(cache, tenant=tenant)
    with pytest.raises(TypeError):
        await put(cache, tenant=tenant)


@pytest.mark.parametrize("ns", [0, -1, True, "1", 1.0])
async def test_ns_must_be_a_positive_int(cache: SemanticCache, ns: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        await find(cache, ns=ns)
    with pytest.raises((TypeError, ValueError)):
        await put(cache, ns=ns)


@pytest.mark.parametrize(
    "vector",
    [(1.0, 0.0, 0.0), (1.0, 0.0, 0.0, 0.0, 0.0), (math.nan, 0.0, 0.0, 0.0), (0.0,) * DIM],
    ids=["short", "long", "nan", "zero"],
)
async def test_vector_must_have_the_dimension_and_be_usable(
    cache: SemanticCache, vector: tuple[float, ...]
) -> None:
    with pytest.raises(ValueError):
        await find(cache, vector=vector)
    with pytest.raises(ValueError):
        await put(cache, vector=vector)


@pytest.mark.parametrize("threshold", [-0.1, 1.01, math.nan])
async def test_threshold_must_be_a_cosine_score(cache: SemanticCache, threshold: float) -> None:
    with pytest.raises(ValueError):
        await find(cache, threshold=threshold)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("system_hash", "not-a-hash"),
        ("system_hash", "A" * 64),
        ("params_hash", ""),
        ("params_hash", "b" * 63),
    ],
)
async def test_hashes_must_be_64_hex(cache: SemanticCache, field: str, value: str) -> None:
    with pytest.raises(ValueError):
        await find(cache, **{field: value})
    with pytest.raises(ValueError) as caught:
        await put(cache, **{field: value})
    assert str(caught.value) == "semantic cache entry is invalid"
    assert caught.value.__context__ is None


async def test_no_system_prompt_is_its_own_scope(cache: SemanticCache) -> None:
    # keys.cache_key gives system_hash "" without a system message.
    await put(cache, system_hash="")

    assert len(await find(cache, system_hash="")) == 1
    assert await find(cache, system_hash=SYSTEM) == []


async def test_digest_must_be_64_hex(cache: SemanticCache) -> None:
    with pytest.raises(ValueError):
        bad = CacheKey(digest="x" * 64, system_hash=SYSTEM, params_hash=PARAMS)
        await cache.upsert(TENANT_A, 1, bad, entry(), VEC, now=NOW, ttl_s=TTL)


@pytest.mark.parametrize("ttl_s", [0, -1])
async def test_ttl_must_be_at_least_a_second(cache: SemanticCache, ttl_s: int) -> None:
    with pytest.raises(ValueError):
        await put(cache, ttl_s=ttl_s)


def test_entry_rejects_empty_answer_and_extra_fields() -> None:
    with pytest.raises(ValueError):
        entry(answer="")
    with pytest.raises(ValueError):
        entry(tenant_id=str(TENANT_A))


def test_dimension_must_be_positive() -> None:
    with pytest.raises(ValueError):
        SemanticCache(AsyncQdrantClient(location=":memory:"), dim=0)


# failures


def httpx_headers() -> Any:
    import httpx

    return httpx.Headers()


QDRANT_FAILURES = [
    UnexpectedResponse(500, "Internal", f"{PROMPT} {ANSWER}".encode(), httpx_headers()),
    ResponseHandlingException(ConnectionError(f"refused {PROMPT}")),
    ConnectionRefusedError(f"refused {PROMPT}"),
]


def assert_clean(exc: BaseException) -> None:
    assert exc.__cause__ is None
    assert exc.__context__ is None
    text = str(exc) + repr(exc) + repr(exc.args)
    for secret in (PROMPT, ANSWER, "jane", str(TENANT_A)):
        assert secret not in text


@pytest.mark.parametrize("failure", QDRANT_FAILURES, ids=["http500", "handling", "oserror"])
async def test_search_failure_is_unavailable_with_fixed_text(
    client: AsyncQdrantClient, cache: SemanticCache, failure: Exception
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise failure

    client.query_points = broken  # type: ignore[method-assign]

    with pytest.raises(SemanticCacheUnavailableError) as caught:
        await find(cache)

    assert_clean(caught.value)


@pytest.mark.parametrize("failure", QDRANT_FAILURES, ids=["http500", "handling", "oserror"])
async def test_upsert_failure_is_unavailable_with_fixed_text(
    client: AsyncQdrantClient, cache: SemanticCache, failure: Exception
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise failure

    client.upsert = broken  # type: ignore[method-assign]

    with pytest.raises(SemanticCacheUnavailableError) as caught:
        await put(cache)

    assert_clean(caught.value)


@pytest.mark.parametrize("failure", QDRANT_FAILURES, ids=["http500", "handling", "oserror"])
async def test_ensure_collection_failure_is_unavailable(
    client: AsyncQdrantClient, failure: Exception
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise failure

    client.collection_exists = broken  # type: ignore[method-assign]

    with pytest.raises(SemanticCacheUnavailableError) as caught:
        await SemanticCache(client, dim=DIM).ensure_collection()

    assert_clean(caught.value)


@pytest.mark.parametrize("now", [-1, True, 1.5, "1"])
async def test_now_must_be_unix_seconds(cache: SemanticCache, now: Any) -> None:
    with pytest.raises(ValueError):
        await find(cache, now=now)
    with pytest.raises(ValueError):
        await put(cache, now=now)


async def test_create_error_other_than_a_lost_race_is_unavailable(
    client: AsyncQdrantClient,
) -> None:
    async def forbidden(*args: Any, **kwargs: Any) -> bool:
        raise UnexpectedResponse(403, "Forbidden", f"{PROMPT}".encode(), httpx_headers())

    client.create_collection = forbidden  # type: ignore[method-assign]

    with pytest.raises(SemanticCacheUnavailableError) as caught:
        await SemanticCache(client, dim=DIM).ensure_collection()

    assert_clean(caught.value)
    assert not await client.collection_exists(COLLECTION)


async def test_from_url_owns_a_rest_client_without_touching_the_network() -> None:
    store = SemanticCache.from_url("http://127.0.0.1:9", dim=DIM)  # nothing listens there

    try:
        assert QDRANT_TIMEOUT_S >= 1
        with pytest.raises(SemanticCacheUnavailableError):
            await find(store)
    finally:
        await store.close()


# reviews: the filter must be sent (not only re-checked), 429s, reprs, canonical tenant


async def test_search_sends_the_full_scope_filter_to_qdrant(
    client: AsyncQdrantClient, cache: SemanticCache
) -> None:
    seen: dict[str, Any] = {}
    original = client.query_points

    async def spy(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return await original(*args, **kwargs)

    client.query_points = spy  # type: ignore[method-assign]

    await find(cache, ns=7, now=NOW + 3)

    conditions = {c.key: c for c in seen["query_filter"].must}
    assert set(conditions) == {
        "tenant_id",
        "ns",
        "model",
        "system_hash",
        "params_hash",
        "expires_at",
    }
    assert len(seen["query_filter"].must) == 6
    assert conditions["tenant_id"].match == models.MatchValue(value=str(TENANT_A))
    assert conditions["ns"].match == models.MatchValue(value=7)
    assert conditions["model"].match == models.MatchValue(value=MODEL)
    assert conditions["system_hash"].match == models.MatchValue(value=SYSTEM)
    assert conditions["params_hash"].match == models.MatchValue(value=PARAMS)
    assert conditions["expires_at"].range == models.Range(gt=NOW + 3)
    assert seen["limit"] == SEARCH_LIMIT
    assert seen["score_threshold"] == THRESHOLD
    assert not seen.get("should") and not seen.get("must_not")


async def test_other_tenants_closer_points_cannot_crowd_out_own_entry(
    cache: SemanticCache,
) -> None:
    # Fails if the scope is applied in Python after a global top 3: B fills the top 3.
    for n in range(5):
        await put(cache, tenant=TENANT_B, n=n, vector=VEC, answer=f"b{n}")
    own = (0.96, math.sqrt(1 - 0.96**2), 0.0, 0.0)
    await put(cache, tenant=TENANT_A, n=99, vector=own, answer="mine")

    found = await find(cache, tenant=TENANT_A, vector=VEC)

    assert [c.answer for c in found] == ["mine"]


async def test_qdrant_429_is_unavailable(client: AsyncQdrantClient, cache: SemanticCache) -> None:
    from qdrant_client.common.client_exceptions import ResourceExhaustedResponse

    async def busy(*args: Any, **kwargs: Any) -> Any:
        raise ResourceExhaustedResponse(f"slow down {PROMPT}", 5)

    client.query_points = busy  # type: ignore[method-assign]
    client.upsert = busy  # type: ignore[method-assign]

    with pytest.raises(SemanticCacheUnavailableError) as on_search:
        await find(cache)
    with pytest.raises(SemanticCacheUnavailableError) as on_upsert:
        await put(cache)

    assert_clean(on_search.value)
    assert_clean(on_upsert.value)


async def test_reprs_never_show_the_prompt_or_answer(cache: SemanticCache) -> None:
    await put(cache)
    [candidate] = await find(cache)

    for obj in (entry(), candidate):
        assert PROMPT not in repr(obj)
        assert ANSWER not in repr(obj)


class _SneakyUUID(uuid.UUID):
    def __str__(self) -> str:
        return str(TENANT_B)


async def test_uuid_subclass_cannot_choose_another_tenants_scope(cache: SemanticCache) -> None:
    sneaky = _SneakyUUID(str(TENANT_A))
    await put(cache, tenant=TENANT_B, answer="for B")

    assert await find(cache, tenant=sneaky) == []
    written = await put(cache, tenant=sneaky, answer="for A")

    assert written == point_id(TENANT_A, 1, digest(1))
    assert [c.answer for c in await find(cache, tenant=TENANT_A)] == ["for A"]
    assert [c.answer for c in await find(cache, tenant=TENANT_B)] == ["for B"]


# --- record_hit (T5.5) -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tenant", "pid", "hits", "error"),
    [
        ("x", uuid.uuid4(), 0, TypeError),
        (TENANT_A, "not-a-uuid", 0, TypeError),
        (TENANT_A, uuid.uuid4(), -1, ValueError),
        (TENANT_A, uuid.uuid4(), True, ValueError),
    ],
)
async def test_record_hit_checks_its_arguments(
    cache: SemanticCache, tenant: Any, pid: Any, hits: Any, error: type[Exception]
) -> None:
    with pytest.raises(error):
        await cache.record_hit(tenant, 1, pid, hits)


async def test_record_hit_failure_is_unavailable_and_unchained(
    cache: SemanticCache, client: AsyncQdrantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise ResponseHandlingException(OSError(PROMPT))

    monkeypatch.setattr(client, "set_payload", broken)

    with pytest.raises(SemanticCacheUnavailableError) as info:
        await cache.record_hit(TENANT_A, 1, uuid.uuid4(), 0)
    assert info.value.__context__ is None


async def test_delete_expired_removes_only_expired_points_of_every_tenant(
    cache: SemanticCache, client: AsyncQdrantClient
) -> None:
    await put(cache, TENANT_A, n=1, now=NOW, ttl_s=10)  # expires at NOW + 10
    await put(cache, TENANT_B, n=2, now=NOW, ttl_s=10)
    await put(cache, TENANT_A, n=3, now=NOW, ttl_s=1000)  # still live
    await put(cache, TENANT_B, n=4, now=NOW, ttl_s=11)  # one second from the edge: kept

    deleted = await cache.delete_expired(now=NOW + 10)  # expires_at <= now is expired

    assert deleted == 2
    assert (await client.count(COLLECTION, exact=True)).count == 2
    assert len(await find(cache, now=NOW + 10)) == 1  # the live tenant-A entry


async def test_delete_expired_with_nothing_expired_deletes_nothing(cache: SemanticCache) -> None:
    await put(cache, now=NOW, ttl_s=TTL)
    assert await cache.delete_expired(now=NOW) == 0


async def test_delete_expired_rejects_a_bad_time(cache: SemanticCache) -> None:
    with pytest.raises(ValueError, match="now"):
        await cache.delete_expired(now=-1)


async def test_delete_expired_failure_is_unavailable_with_fixed_text() -> None:
    broken = AsyncQdrantClient(url="http://127.0.0.1:1", timeout=1, check_compatibility=False)
    cache = SemanticCache(broken, dim=DIM)
    with pytest.raises(SemanticCacheUnavailableError) as exc:
        await cache.delete_expired(now=NOW)
    assert exc.value.__cause__ is None
    await broken.close()
