"""Read-through lookup shared by API keys and tenant state (OD-11, ADR-017).

Fresh cache hit → returned. Stale hit or miss → the directory (Postgres); its answer is
written back with compare-and-set on the read's start time, so it never replaces an entry
written since (e.g. by an admin route). Directory down → a stale hit is served (logged
`<store>_served_stale`); with no entry at all, StoreUnavailableError for the caller to map
(503). After a directory failure, stale hits are served without retrying it for
DIRECTORY_RETRY_S. A row Postgres returns but the gateway cannot use (DirectoryDataError) is
503 for that caller alone: no stale value, no backoff. Cache down → directory only. Misses
are not cached.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import structlog

from gateway.auth.errors import DirectoryDataError, StoreUnavailableError
from gateway.auth.freshness import DirectoryBackoff, age_s, is_fresh

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Cached[V]:
    value: V
    fetched_at_ms: int  # when the Postgres read (or admin write) that produced it started


class StampClock:
    """Epoch milliseconds for entry stamps, never smaller than the last one it returned.

    Entries outlive the process, so stamps are wall time. But ordering must survive a wall
    clock step back: a Postgres read stamped 1000, then a step back to 500, then an admin
    revoke stamped 510 would let the read's write-back (1000 > 510) replace the revocation.
    Never going backwards keeps "stamped after the commit" true in one process (ADR-001);
    during a step back stamps crawl (+1 per call) until the wall clock catches up."""

    def __init__(self, wall_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000) -> None:
        self._wall_ms = wall_ms
        self._last = 0

    def __call__(self) -> int:
        self._last = max(self._wall_ms(), self._last + 1)
        return self._last


# One per process: the request path and the admin routes must share it.
wall_clock_ms = StampClock()


def monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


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
    if hit is not None and not backoff.ready():
        return _serve_stale(hit, read_started_ms, store)
    try:
        found = await directory.find(key)
    except DirectoryDataError:
        # Postgres is up but this row is unusable: fail closed for this caller only (no stale
        # value, no backoff that would skip Postgres for everyone else).
        logger.warning(f"{store}_directory_invalid")
        raise
    except StoreUnavailableError:
        backoff.failed()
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
