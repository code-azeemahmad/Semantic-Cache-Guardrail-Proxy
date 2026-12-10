"""L1 exact cache: `exact:{tenant}:{ns}:{sha256}` JSON strings with the tenant's TTL
(docs/database.md section 2, docs/design.md step 7 and 13).

Keys come only from `keys.exact_key`, so every entry is scoped to a tenant and its cache
namespace (bumping `cache_ns` flushes the tenant). Values are validated on read; an invalid
value is a miss and is deleted. Writes overwrite (`cache=refresh` replaces the entry).

Redis failures raise `CacheUnavailableError`, which carries no key, digest or tenant: the
caller skips L1 and answers from upstream (FM-2). Callers write only eligible, complete,
checked answers; this module refuses an empty one but does not judge the rest.
"""

import uuid
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from gateway.cache.keys import exact_key

NonNegative = Annotated[int, Field(ge=0)]


class CacheUnavailableError(Exception):
    """Redis could not be read or written; the request goes on without L1."""

    def __init__(self) -> None:
        super().__init__("exact cache unavailable")


class CachedUsage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_tokens: NonNegative
    completion_tokens: NonNegative


class CachedAnswer(BaseModel):
    """One stored answer. Holds the answer text but never the prompt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    answer: str = Field(min_length=1)
    model: str = Field(min_length=1)  # the resolved model that wrote it
    usage: CachedUsage
    created_at: NonNegative  # unix seconds, from the caller's clock


class ExactCache:
    def __init__(self, redis: "Redis") -> None:
        self._redis = redis

    async def get(self, tenant_id: uuid.UUID, ns: int, digest: str) -> CachedAnswer | None:
        key = exact_key(tenant_id, ns, digest)
        try:
            try:
                raw = await self._redis.get(key)
                if raw is None:
                    return None
                return CachedAnswer.model_validate_json(raw)
            except (ValidationError, UnicodeDecodeError):  # not ours, or not UTF-8: a miss
                await self._redis.delete(key)
                return None
        except (RedisError, OSError) as exc:
            raise CacheUnavailableError from exc

    async def put(
        self, tenant_id: uuid.UUID, ns: int, digest: str, answer: CachedAnswer, ttl_s: int
    ) -> None:
        if ttl_s < 1:
            raise ValueError("ttl must be at least 1 second")
        key = exact_key(tenant_id, ns, digest)
        try:
            await self._redis.set(key, answer.model_dump_json(), ex=ttl_s)
        except (RedisError, OSError) as exc:
            raise CacheUnavailableError from exc
