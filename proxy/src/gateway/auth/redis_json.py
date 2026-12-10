"""A Redis cache of one pydantic model per key (JSON, with a TTL).

Values are validated on read; an invalid value is treated as a miss and deleted, so the
directory decides. put() is SET NX EX (a write-back never replaces an entry written since,
e.g. by an admin route); overwrite() replaces whatever is there (admin writes, after the
Postgres commit).
"""

from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from gateway.auth.errors import StoreUnavailableError


class RedisJsonCache[M: BaseModel]:
    def __init__(self, redis: "Redis", *, prefix: str, model: type[M]) -> None:
        self._redis = redis
        self._prefix = prefix
        self._model = model

    def redis_key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    async def get(self, key: str) -> M | None:
        try:
            raw = await self._redis.get(self.redis_key(key))
            if raw is None:
                return None
            try:
                return self._model.model_validate_json(raw)
            except ValidationError:
                await self._redis.delete(self.redis_key(key))
                return None
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc

    async def put(self, key: str, value: M, ttl_s: int) -> None:
        await self._set(key, value, ttl_s, nx=True)

    async def overwrite(self, key: str, value: M, ttl_s: int) -> None:
        await self._set(key, value, ttl_s, nx=False)

    async def delete(self, key: str) -> None:
        try:
            await self._redis.delete(self.redis_key(key))
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc

    async def _set(self, key: str, value: M, ttl_s: int, *, nx: bool) -> None:
        try:
            await self._redis.set(self.redis_key(key), value.model_dump_json(), ex=ttl_s, nx=nx)
        except (RedisError, OSError) as exc:
            raise StoreUnavailableError from exc
