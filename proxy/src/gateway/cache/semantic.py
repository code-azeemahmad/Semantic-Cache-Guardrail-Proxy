"""L2 semantic cache: the Qdrant collection `semantic_cache` (docs/database.md section 3,
docs/design.md section 5).

The only module that imports `qdrant_client`. Every query and write takes `tenant_id` and
`ns` and puts them in the filter or the payload; the tenant comes from the authenticated
key, never the request body. Searches always filter `expires_at > now` (Qdrant has no TTL)
and re-check every returned payload against the query, so a point that is malformed or
outside the scope is dropped rather than served.

Qdrant failures raise `SemanticCacheUnavailableError` with fixed text and nothing chained
(an upsert's request body holds the prompt and the answer): the caller skips L2 (FM-1).
Only answers that passed the storage policy may be written; this module checks shapes, not
eligibility. `ensure_collection` is collection-level and reads no tenant data.
"""

import math
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, Final

import httpx
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.common.client_exceptions import QdrantException
from qdrant_client.http.exceptions import ApiException, ResponseHandlingException

from gateway.cache.exact import CachedUsage
from gateway.cache.keys import CacheKey, check_scope, is_digest, point_id, tenant_text

COLLECTION: Final = "semantic_cache"
SEARCH_LIMIT: Final = 3
HNSW_PAYLOAD_M: Final = 16  # m=0 + payload_m: per-tenant graphs (Qdrant >= 1.11)
QDRANT_TIMEOUT_S: Final = 2  # whole seconds (client API); the orchestrator owns the L2 budget
CONFLICT: Final = 409
# QdrantException: e.g. ResourceExhaustedResponse on a 429, which is not an ApiException.
_QDRANT_ERRORS: Final = (
    ApiException,
    QdrantException,
    ResponseHandlingException,
    httpx.HTTPError,
    OSError,
)

KEYWORD_FIELDS: Final = ("model", "system_hash", "params_hash")
PAYLOAD_FIELDS: Final = (
    "tenant_id",
    "ns",
    "model",
    "system_hash",
    "params_hash",
    "prompt_norm",
    "answer",
    "usage",
    "created_at",
    "expires_at",
    "hit_count",
    "embedding_model",
)

NonNegative = Annotated[int, Field(ge=0)]


def _hash(value: str) -> str:
    if not is_digest(value):
        raise ValueError("must be 64 lowercase hex characters")
    return value


def _system_hash(value: str) -> str:
    return value if value == "" else _hash(value)  # "" = no system message (keys.py)


Hash = Annotated[str, AfterValidator(_hash)]
SystemHash = Annotated[str, AfterValidator(_system_hash)]


class SemanticCacheUnavailableError(Exception):
    """Qdrant could not be reached or answered with an error; the request skips L2."""

    def __init__(self, operation: str) -> None:
        super().__init__(f"semantic cache unavailable ({operation})")


class CollectionMismatchError(Exception):
    """The existing collection was built for other vectors: never compare across them."""


class SemanticEntry(BaseModel):
    """What the caller writes, besides the scope (tenant, ns), the `CacheKey` and the vector.
    The prompt and answer are kept out of `repr`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_norm: str = Field(min_length=1, repr=False)
    answer: str = Field(min_length=1, repr=False)
    model: str = Field(min_length=1)
    usage: CachedUsage
    created_at: NonNegative
    embedding_model: str = Field(min_length=1)


class StoredPayload(SemanticEntry):
    """A point's payload as written; validated again on every read."""

    tenant_id: uuid.UUID
    ns: int = Field(ge=1, strict=True)
    system_hash: SystemHash
    params_hash: Hash
    expires_at: NonNegative
    hit_count: NonNegative


@dataclass(frozen=True, slots=True)
class SemanticCandidate:
    point_id: uuid.UUID = field(repr=False)  # UUIDv5 of tenant, ns and prompt digest
    score: float
    prompt_norm: str = field(repr=False)
    answer: str = field(repr=False)
    model: str
    usage: CachedUsage
    created_at: int
    hit_count: int
    expires_at: int


def _connect(url: str) -> AsyncQdrantClient:
    """REST client; the version check is off (both sides are pinned, and it would make a
    blocking request in a background thread)."""
    return AsyncQdrantClient(url=url, timeout=QDRANT_TIMEOUT_S, check_compatibility=False)


def _check_time(now: int) -> None:
    if isinstance(now, bool) or not isinstance(now, int) or now < 0:
        raise ValueError("now must be a non-negative int (unix seconds)")


class SemanticCache:
    """Owns its Qdrant client: the app keeps this object, never the raw client, so nothing
    else can query the collection without the tenant filter. Tests pass a local client."""

    def __init__(self, client: AsyncQdrantClient, dim: int) -> None:
        if dim <= 0:
            raise ValueError("dim must be positive")
        self._client = client
        self._dim = dim

    @classmethod
    def from_url(cls, url: str, dim: int) -> "SemanticCache":
        return cls(_connect(url), dim)

    async def close(self) -> None:
        await self._client.close()

    def _check_vector(self, vector: tuple[float, ...]) -> list[float]:
        if len(vector) != self._dim:
            raise ValueError(f"vector has {len(vector)} dimensions, expected {self._dim}")
        if not all(math.isfinite(v) for v in vector):
            raise ValueError("vector has a non-finite value")
        if not any(vector):
            raise ValueError("zero vector has no cosine similarity")
        return [float(v) for v in vector]

    async def ensure_collection(self) -> None:
        """Create the collection and its payload indexes, or check the existing one."""
        failure = False
        try:
            if not await self._client.collection_exists(COLLECTION):
                await self._create_collection()
            info = await self._client.get_collection(COLLECTION)
            self._check_params(info.config.params.vectors)
            await self._create_indexes()
        except _QDRANT_ERRORS:
            failure = True
        if failure:
            raise SemanticCacheUnavailableError("ensure_collection")

    async def _create_collection(self) -> None:
        try:
            await self._client.create_collection(
                COLLECTION,
                vectors_config=models.VectorParams(size=self._dim, distance=models.Distance.COSINE),
                hnsw_config=models.HnswConfigDiff(m=0, payload_m=HNSW_PAYLOAD_M),
            )
        except ApiException as exc:
            if getattr(exc, "status_code", None) != CONFLICT:  # lost a creation race: fine
                raise

    def _check_params(self, vectors: Any) -> None:
        if not isinstance(vectors, models.VectorParams):
            raise CollectionMismatchError(f"{COLLECTION} does not hold one unnamed vector")
        if vectors.size != self._dim or vectors.distance != models.Distance.COSINE:
            raise CollectionMismatchError(
                f"{COLLECTION} holds {vectors.size}-dimension {vectors.distance} vectors, "
                f"expected {self._dim}-dimension Cosine: use a new collection"
            )

    async def _create_indexes(self) -> None:
        """Idempotent: creating an index that exists with the same schema is a no-op."""
        schemas: dict[str, models.PayloadSchemaType | models.PayloadSchemaParams] = {
            "tenant_id": models.KeywordIndexParams(
                type=models.KeywordIndexType.KEYWORD, is_tenant=True
            ),
            "ns": models.IntegerIndexParams(
                type=models.IntegerIndexType.INTEGER, lookup=True, range=False
            ),
            "expires_at": models.IntegerIndexParams(
                type=models.IntegerIndexType.INTEGER, lookup=False, range=True
            ),
        }
        schemas.update({name: models.PayloadSchemaType.KEYWORD for name in KEYWORD_FIELDS})
        for name, schema in schemas.items():
            await self._client.create_payload_index(
                COLLECTION, field_name=name, field_schema=schema, wait=True
            )

    async def search(
        self,
        tenant_id: uuid.UUID,
        ns: int,
        *,
        model: str,
        key: CacheKey,
        vector: tuple[float, ...],
        threshold: float,
        now: int,
    ) -> list[SemanticCandidate]:
        """Up to `SEARCH_LIMIT` live candidates in this scope scoring >= `threshold`, best
        first. The scope is in the Qdrant filter: never search globally and filter here."""
        check_scope(tenant_id, ns)
        _hash(key.params_hash)
        _system_hash(key.system_hash)
        _check_time(now)
        if not 0.0 <= threshold <= 1.0:  # also rejects NaN
            raise ValueError("threshold must be between 0 and 1")
        query = self._check_vector(vector)
        scope: dict[str, str | int] = {
            "tenant_id": tenant_text(tenant_id),
            "ns": ns,
            "model": model,
            "system_hash": key.system_hash,
            "params_hash": key.params_hash,
        }
        conditions: list[models.Condition] = [
            models.FieldCondition(key=key, match=models.MatchValue(value=value))
            for key, value in scope.items()
        ]
        conditions.append(models.FieldCondition(key="expires_at", range=models.Range(gt=now)))
        points: list[models.ScoredPoint] | None = None
        try:
            response = await self._client.query_points(
                COLLECTION,
                query=query,
                query_filter=models.Filter(must=conditions),
                limit=SEARCH_LIMIT,
                score_threshold=threshold,
                with_payload=True,
                with_vectors=False,
            )
            points = response.points
        except _QDRANT_ERRORS:
            points = None
        if points is None:
            raise SemanticCacheUnavailableError("search")
        found = (self._candidate(p, scope, threshold, now) for p in points)
        return [c for c in found if c is not None]

    @staticmethod
    def _candidate(
        point: models.ScoredPoint, scope: dict[str, str | int], threshold: float, now: int
    ) -> SemanticCandidate | None:
        """The point as a candidate, or None if its payload is invalid or out of scope."""
        try:
            payload = StoredPayload.model_validate(point.payload or {})
            pid = uuid.UUID(str(point.id))
        except (ValidationError, ValueError):
            return None
        stored = {
            "tenant_id": str(payload.tenant_id),
            "ns": payload.ns,
            "model": payload.model,
            "system_hash": payload.system_hash,
            "params_hash": payload.params_hash,
        }
        if stored != scope or payload.expires_at <= now or point.score < threshold:
            return None
        return SemanticCandidate(
            point_id=pid,
            score=point.score,
            prompt_norm=payload.prompt_norm,
            answer=payload.answer,
            model=payload.model,
            usage=payload.usage,
            created_at=payload.created_at,
            hit_count=payload.hit_count,
            expires_at=payload.expires_at,
        )

    async def upsert(
        self,
        tenant_id: uuid.UUID,
        ns: int,
        key: CacheKey,
        entry: SemanticEntry,
        vector: tuple[float, ...],
        *,
        now: int,
        ttl_s: int,
    ) -> uuid.UUID:
        """Write (or overwrite) the entry at the point ID of its L1 key; returns that ID.

        The digest (point ID) and the filter hashes come from one `CacheKey`, so a point can
        never be stored under one request's ID with another request's scope."""
        pid = point_id(tenant_id, ns, key.digest)  # checks the scope and the digest
        _check_time(now)
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or ttl_s < 1:
            raise ValueError("ttl must be at least 1 second")
        stored: StoredPayload | None = None
        try:
            stored = StoredPayload(
                **entry.model_dump(),
                tenant_id=uuid.UUID(tenant_text(tenant_id)),
                ns=ns,
                system_hash=key.system_hash,
                params_hash=key.params_hash,
                expires_at=now + ttl_s,
                hit_count=0,
            )
        except ValidationError:  # its text can echo the values: raise fixed text, unchained
            stored = None
        if stored is None:
            raise ValueError("semantic cache entry is invalid")
        point = models.PointStruct(
            id=str(pid), vector=self._check_vector(vector), payload=stored.model_dump(mode="json")
        )
        failure = False
        try:
            await self._client.upsert(COLLECTION, points=[point], wait=True)
        except _QDRANT_ERRORS:
            failure = True
        if failure:
            raise SemanticCacheUnavailableError("upsert")
        return pid

    async def delete_expired(self, *, now: int) -> int:
        """Scheduler cleanup (T7.3): delete every point with `expires_at <= now`, across all
        tenants. The one tenant-less write security.md allows: it filters on `expires_at`
        alone and takes no caller input but the time. Searches already ignore expired points,
        so this only frees space; it never replaces the retrieval-time check. Returns the
        number of points that matched just before the delete (approximate under writes)."""
        _check_time(now)
        expired = models.Filter(
            must=[models.FieldCondition(key="expires_at", range=models.Range(lte=now))]
        )
        failure = False
        try:
            matched = (await self._client.count(COLLECTION, count_filter=expired, exact=True)).count
            if matched:
                await self._client.delete(
                    COLLECTION, points_selector=models.FilterSelector(filter=expired), wait=True
                )
        except _QDRANT_ERRORS:
            failure = True
        if failure:
            raise SemanticCacheUnavailableError("delete_expired")
        return matched

    async def record_hit(
        self, tenant_id: uuid.UUID, ns: int, candidate_id: uuid.UUID, hit_count: int
    ) -> None:
        """Set the point's `hit_count` to `hit_count + 1`. Approximate: Qdrant has no atomic
        increment, so concurrent hits can be counted once. The point is selected by ID and
        the tenant/ns filter, and only `hit_count` is written: the scope is never rewritten."""
        check_scope(tenant_id, ns)
        if not isinstance(candidate_id, uuid.UUID):
            raise TypeError("candidate_id must be a uuid.UUID")
        if isinstance(hit_count, bool) or not isinstance(hit_count, int) or hit_count < 0:
            raise ValueError("hit_count must be a non-negative int")
        selector = models.Filter(
            must=[
                models.HasIdCondition(has_id=[str(candidate_id)]),
                models.FieldCondition(
                    key="tenant_id", match=models.MatchValue(value=tenant_text(tenant_id))
                ),
                models.FieldCondition(key="ns", match=models.MatchValue(value=ns)),
            ]
        )
        failure = False
        try:
            await self._client.set_payload(
                COLLECTION, payload={"hit_count": hit_count + 1}, points=selector, wait=False
            )
        except _QDRANT_ERRORS:
            failure = True
        if failure:
            raise SemanticCacheUnavailableError("record_hit")
