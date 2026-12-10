"""Redis key cache: `apikey:{hash}` → KeyRecord JSON with a TTL (docs/database.md section 2).

Keyed by the HMAC, which maps to exactly one tenant (UNIQUE key_hash). Values are validated
on read; an invalid value is treated as a miss and deleted, so the directory decides. Writes
are SET NX EX: only an empty slot is filled.
"""

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from gateway.auth.lookup import KeyRecord, StoreUnavailableError


def cache_key(key_hash: str) -> str:
    return f"apikey:{key_hash}"


class RedisKeyCache:
    def __init__(self, redis: "Redis") -> None:
        self._redis = redis

    async def get(self, key_hash: str) -> KeyRecord | None:
        try:
            raw = await self._redis.get(cache_key(key_hash))
            if raw is None:
                return None
            try:
                return KeyRecord.model_validate_json(raw)
            except ValidationError:
                await self._redis.delete(cache_key(key_hash))
                return None
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc

    async def put(self, key_hash: str, record: KeyRecord, ttl_s: int) -> None:
        try:
            # NX: a write-back from a Postgres read must never replace an entry written since,
            # e.g. the revoke route's revoked record (T2.4), or a revoked key could come back.
            await self._redis.set(cache_key(key_hash), record.model_dump_json(), ex=ttl_s, nx=True)
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc

    async def store_revoked(self, key_hash: str, record: KeyRecord, ttl_s: int) -> None:
        """Overwrite with a revoked record (revoke route, after the Postgres commit).

        Unlike put(), this replaces whatever is there, so a cached active entry dies now.
        """
        revoked = record.model_copy(update={"revoked": True})
        try:
            await self._redis.set(cache_key(key_hash), revoked.model_dump_json(), ex=ttl_s)
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc
