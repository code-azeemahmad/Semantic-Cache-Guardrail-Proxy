"""When a cached key or tenant entry must be re-checked against Postgres (OD-11, ADR-017).

Pure: no I/O, time is a parameter (the wall clock is read_through.wall_clock_ms). An entry
is fresh for AUTH_CACHE_FRESH_S after the Postgres read that produced it (or the admin write
that replaced it); after that it is re-read on the next request, and served stale only while
Postgres cannot answer. Redis keeps it for AUTH_CACHE_STALE_S, which bounds how long a stale
entry can be served. If the clock moves back, entries stamped "in the future" are re-read on
every request (and not replaced) until they expire: slower, never wrong.
"""

from typing import Final

AUTH_CACHE_FRESH_S: Final = 300
AUTH_CACHE_STALE_S: Final = 3600
# After a failed directory read, stale entries are served without asking Postgres again for
# this long, so a hung database (2 s connect timeout) does not slow every request.
DIRECTORY_RETRY_S: Final = 5


def is_fresh(fetched_at_ms: int, now_ms: int) -> bool:
    """An entry stamped in the future (clock moved back) is not fresh: re-read it."""
    age_ms = now_ms - fetched_at_ms
    return 0 <= age_ms < AUTH_CACHE_FRESH_S * 1000


def age_s(fetched_at_ms: int, now_ms: int) -> int:
    return max(0, now_ms - fetched_at_ms) // 1000


class DirectoryBackoff:
    """Remembers a failed directory read for DIRECTORY_RETRY_S (one process, ADR-001)."""

    def __init__(self) -> None:
        self._retry_at_ms = 0

    def ready(self, now_ms: int) -> bool:
        return now_ms >= self._retry_at_ms

    def failed(self, now_ms: int) -> None:
        self._retry_at_ms = now_ms + DIRECTORY_RETRY_S * 1000

    def succeeded(self) -> None:
        self._retry_at_ms = 0
