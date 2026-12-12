"""Read-through lookup shared by API keys and tenant state (OD-11, ADR-017).

Fresh cache hit → returned. Stale hit or miss → the directory (Postgres); its answer is
written back with compare-and-set on the read's start time, so it never replaces an entry
written since (e.g. by an admin route). Directory down → a stale hit is served (logged
`<store>_served_stale`); with no entry at all, StoreUnavailableError for the caller to map
(503). After a directory failure, stale hits are served without retrying it for
DIRECTORY_RETRY_S. Cache down → directory only. Misses are not cached.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import structlog

from gateway.auth.errors import StoreUnavailableError
from gateway.auth.freshness import DirectoryBackoff, age_s, is_fresh

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Cached[V]:
    value: V
    fetched_at_ms: int  # when the Postgres read (or admin write) that produced it started


def wall_clock_ms() -> int:
    """Epoch milliseconds: entries outlive the process, so a monotonic clock will not do."""
    return time.time_ns() // 1_000_000


class Cache[V](Protocol):
    async def get(self, key: str) -> Cached[V] | None: ...

    async def put(self, key: str, value: V, fetched_at_ms: int) -> None:
        """Store only if no entry exists or the stored one is older (compare-and-set)."""
        ...


class Directory[V](Protocol):
    async def find(self, key: str) -> V | None: ...


async def read_through[V](
    key: str,
    cache: Cache[V],
    directory: Directory[V],
    *,
    clock_ms: Callable[[], int],
    backoff: DirectoryBackoff,
    store: str,
) -> V | None:
    """`store` names the log events: `<store>_cache_unavailable`, ..."""
    cache_up = True
    try:
        hit = await cache.get(key)
    except StoreUnavailableError:
        logger.warning(f"{store}_cache_unavailable")
        cache_up, hit = False, None
    read_started_ms = clock_ms()
    if hit is not None and is_fresh(hit.fetched_at_ms, read_started_ms):
        return hit.value
    if hit is not None and not backoff.ready(read_started_ms):
        return _serve_stale(hit, read_started_ms, store)
    try:
        found = await directory.find(key)
    except StoreUnavailableError:
        backoff.failed(clock_ms())
        if hit is not None:
            return _serve_stale(hit, read_started_ms, store)
        logger.warning(f"{store}_directory_unavailable")
        raise
    backoff.succeeded()
    if found is not None and cache_up:
        try:
            await cache.put(key, found, read_started_ms)
        except StoreUnavailableError:
            logger.warning(f"{store}_cache_unavailable")
    return found


def _serve_stale[V](hit: Cached[V], now_ms: int, store: str) -> V:
    logger.warning(f"{store}_served_stale", age_s=age_s(hit.fetched_at_ms, now_ms))
    return hit.value
