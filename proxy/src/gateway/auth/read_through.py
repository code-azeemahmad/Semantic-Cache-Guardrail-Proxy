"""Read-through lookup shared by API keys and tenant state.

Cache first; on a miss the directory (Postgres), whose answer is written back with SET NX
(never over an entry written since, e.g. by an admin route). Cache down → directory only;
directory down → StoreUnavailableError for the caller to map (503). Misses are not cached.
"""

from typing import Protocol

import structlog

from gateway.auth.errors import StoreUnavailableError

logger = structlog.get_logger(__name__)


class Cache[V](Protocol):
    async def get(self, key: str) -> V | None: ...

    async def put(self, key: str, value: V, ttl_s: int) -> None:
        """Store only if no entry exists (never overwrite)."""
        ...


class Directory[V](Protocol):
    async def find(self, key: str) -> V | None: ...


async def read_through[V](
    key: str, cache: Cache[V], directory: Directory[V], *, ttl_s: int, store: str
) -> V | None:
    """`store` names the log events: `<store>_cache_unavailable`, ..."""
    cache_up = True
    try:
        hit = await cache.get(key)
    except StoreUnavailableError:
        logger.warning(f"{store}_cache_unavailable")
        cache_up, hit = False, None
    if hit is not None:
        return hit
    try:
        found = await directory.find(key)
    except StoreUnavailableError:
        logger.warning(f"{store}_directory_unavailable")
        raise
    if found is not None and cache_up:
        try:
            await cache.put(key, found, ttl_s)
        except StoreUnavailableError:
            logger.warning(f"{store}_cache_unavailable")
    return found
