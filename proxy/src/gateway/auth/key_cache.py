"""Redis key cache: `apikey:{hash}` → stamped KeyRecord JSON (docs/database.md section 2).

Keyed by the HMAC, which maps to exactly one tenant (UNIQUE key_hash). put() is
compare-and-set on the read time, so a write-back from a Postgres read that started before
the revoke route's write never replaces its revoked record (T2.4, ADR-017).
"""

from redis.asyncio import Redis

from gateway.auth.lookup import KeyRecord
from gateway.auth.redis_json import RedisJsonCache

KEY_CACHE_PREFIX = "apikey:"


def cache_key(key_hash: str) -> str:
    return f"{KEY_CACHE_PREFIX}{key_hash}"


class RedisKeyCache(RedisJsonCache[KeyRecord]):
    def __init__(self, redis: "Redis") -> None:
        super().__init__(redis, prefix=KEY_CACHE_PREFIX, model=KeyRecord)

    async def store_revoked(self, key_hash: str, record: KeyRecord, fetched_at_ms: int) -> None:
        """Overwrite with a revoked record (revoke route, after the Postgres commit, stamped
        with the current time so no earlier read can replace it)."""
        await self.overwrite(key_hash, record.model_copy(update={"revoked": True}), fetched_at_ms)
