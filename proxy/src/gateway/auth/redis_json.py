"""A Redis cache of one pydantic model per key, stamped with when it was read (ADR-017).

Stored as `{"fetched_at_ms": <int>, "value": {...}}` with a AUTH_CACHE_STALE_S expiry; the
caller decides freshness (auth/freshness.py). Values are validated on read; an invalid value
(including the pre-ADR-017 bare model) is treated as a miss and deleted unless it changed
meanwhile (compare-and-delete), so the directory decides.

put() is compare-and-set: it writes only when no entry exists or the stored one was fetched
earlier (WATCH/MULTI; if another writer touches the key meanwhile, the put is dropped, since
that writer's entry is at least as new). overwrite() replaces whatever is there (admin
writes, after the Postgres commit, stamped with the current time).
"""

import json
from typing import Any

from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError, WatchError

from gateway.auth.errors import StoreUnavailableError
from gateway.auth.freshness import AUTH_CACHE_STALE_S
from gateway.auth.read_through import Cached

FETCHED_AT = "fetched_at_ms"


class RedisJsonCache[M: BaseModel]:
    def __init__(self, redis: "Redis", *, prefix: str, model: type[M]) -> None:
        self._redis = redis
        self._prefix = prefix
        self._model = model

    def redis_key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    async def get(self, key: str) -> Cached[M] | None:
        try:
            raw = await self._redis.get(self.redis_key(key))
            if raw is None:
                return None
            entry = self._decode(raw)
            if entry is None:
                await self._delete_if_unchanged(self.redis_key(key), raw)
            return entry
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc

    async def _delete_if_unchanged(self, redis_key: str, raw: str | bytes) -> None:
        """Drop an invalid value, but never a valid one written since it was read."""
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                await pipe.watch(redis_key)
                if await pipe.get(redis_key) != raw:
                    return
                pipe.multi()  # type: ignore[no-untyped-call]
                pipe.delete(redis_key)
                await pipe.execute()
        except WatchError:
            return

    async def put(self, key: str, value: M, fetched_at_ms: int) -> None:
        redis_key = self.redis_key(key)
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                await pipe.watch(redis_key)
                current = await pipe.get(redis_key)
                stored = None if current is None else _stamp(_load(current))
                if stored is not None and stored >= fetched_at_ms:
                    return  # an entry at least as new is there (e.g. an admin write)
                pipe.multi()  # type: ignore[no-untyped-call]
                pipe.set(redis_key, self._encode(value, fetched_at_ms), ex=AUTH_CACHE_STALE_S)
                await pipe.execute()
        except WatchError:
            return  # written concurrently: that entry is at least as new as this read
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc

    async def overwrite(self, key: str, value: M, fetched_at_ms: int) -> None:
        try:
            await self._redis.set(
                self.redis_key(key), self._encode(value, fetched_at_ms), ex=AUTH_CACHE_STALE_S
            )
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc

    async def delete(self, key: str) -> None:
        try:
            await self._redis.delete(self.redis_key(key))
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc

    @staticmethod
    def _encode(value: M, fetched_at_ms: int) -> str:
        return json.dumps({FETCHED_AT: fetched_at_ms, "value": value.model_dump(mode="json")})

    def _decode(self, raw: str | bytes) -> Cached[M] | None:
        doc = _load(raw)
        fetched_at = _stamp(doc)
        if doc is None or fetched_at is None or set(doc) != {FETCHED_AT, "value"}:
            return None
        try:
            return Cached(self._model.model_validate(doc["value"]), fetched_at)
        except ValidationError:
            return None


def _stamp(doc: dict[str, Any] | None) -> int | None:
    """The envelope's stamp, or None for anything that is not an envelope (treated as absent)."""
    stamp = None if doc is None else doc.get(FETCHED_AT)
    if isinstance(stamp, int) and not isinstance(stamp, bool) and stamp >= 0:
        return stamp
    return None


def _load(raw: str | bytes) -> dict[str, Any] | None:
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return doc if isinstance(doc, dict) else None
