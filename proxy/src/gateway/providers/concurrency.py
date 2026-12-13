"""Admission limiter in front of the model (docs/design.md step 9, failure mode FM-7).

At most `max_inflight` upstream calls run at once (matching Ollama's own parallelism, so
requests wait here and not inside Ollama), and at most `max_queue` more wait, each for at
most `queue_timeout_s`. A caller that finds the queue full, or waits too long, gets 503
`overloaded` with `Retry-After`; nothing has reached the model by then.

`acquire()` returns a `Slot` that must be released exactly once on every exit of the call it
guards (the release is idempotent). A caller cancelled while waiting leaves the queue and
never holds a slot. Waiters are served in arrival order.

`refuse_when_full()` is the cheap check that runs before authentication (ADR-018), narrowed to
sustained overload (ADR-020): a chat request is refused at once only while every slot and
waiting place is taken *and* a caller was refused at the queue itself (step 9, queue full)
within the last `SUSTAINED_OVERLOAD_WINDOW_S`. A short spike that only fills the queue never
arms it, so cache hits and auth work as usual; in a flood, shed traffic stops paying for auth,
rate limiting and guardrails on the event loop. Early refusals do not re-arm it: when the
window lapses, the next caller that finds the queue full at step 9 does.
"""

import asyncio
import time
from collections.abc import Callable
from types import TracebackType
from typing import Self

import structlog

from gateway.api.errors import OverloadedError
from gateway.metrics import prom

logger = structlog.get_logger(__name__)

ADMISSION_RETRY_AFTER_S = 5
# How long a refusal at the queue (step 9) keeps the early refusal armed (ADR-020): about one
# model call (miss p95 5.5 s), so a flood keeps it armed and a lone spike does not.
SUSTAINED_OVERLOAD_WINDOW_S = 5.0


class Slot:
    """One running call's place; release it when the call ends, however it ends."""

    def __init__(self, limiter: "AdmissionLimiter") -> None:
        self._limiter: AdmissionLimiter | None = limiter

    def release(self) -> None:
        limiter, self._limiter = self._limiter, None
        if limiter is not None:
            limiter.release_slot()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


class AdmissionLimiter:
    def __init__(
        self,
        max_inflight: int,
        max_queue: int,
        queue_timeout_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_inflight < 1 or max_queue < 1 or queue_timeout_s <= 0:
            raise ValueError("limits must be positive")
        self._clock = clock
        self._last_full_refusal: float | None = None
        self._max_queue = max_queue
        self._queue_timeout_s = queue_timeout_s
        self._semaphore = asyncio.Semaphore(max_inflight)
        self._inflight = 0
        self._waiting = 0

    @property
    def inflight(self) -> int:
        return self._inflight

    @property
    def max_queue(self) -> int:
        """Most callers that may wait (for the queue_capacity gauge)."""
        return self._max_queue

    @property
    def waiting(self) -> int:
        """Callers queued for a slot (a gauge for Phase 7; the verifier skips when above 0)."""
        return self._waiting

    @property
    def queue_full(self) -> bool:
        """True while a new caller would be refused at once: no free slot, no waiting place."""
        return self._semaphore.locked() and self._waiting >= self._max_queue

    @property
    def sustained_overload(self) -> bool:
        """A caller was refused at the queue (step 9) within the window (ADR-020)."""
        last = self._last_full_refusal
        return last is not None and self._clock() - last < SUSTAINED_OVERLOAD_WINDOW_S

    def refuse_when_full(self) -> None:
        """Raise 503 `overloaded` if the queue is full under sustained overload (ADR-018,
        ADR-020); otherwise do nothing. Reads the counters only: no await, nothing reserved."""
        if self.queue_full and self.sustained_overload:
            raise self._reject("queue_full_early")

    def _reject(self, reason: str) -> OverloadedError:
        logger.info("admission_rejected", admission_reason=reason)
        prom.record_admission_rejected(reason)
        return OverloadedError(retry_after_s=ADMISSION_RETRY_AFTER_S)

    def _take(self) -> Slot:
        self._inflight += 1
        return Slot(self)

    def release_slot(self) -> None:
        self._inflight -= 1
        self._semaphore.release()

    async def acquire(self) -> Slot:
        if not self._semaphore.locked():  # a free slot and nobody ahead; does not suspend
            await self._semaphore.acquire()
            prom.record_queue_wait(0.0)
            return self._take()
        if self._waiting >= self._max_queue:
            self._last_full_refusal = self._clock()
            raise self._reject("queue_full")
        self._waiting += 1
        queued_at = time.perf_counter()
        try:
            async with asyncio.timeout(self._queue_timeout_s):
                await self._semaphore.acquire()
        except TimeoutError:
            raise self._reject("queue_timeout") from None
        finally:
            self._waiting -= 1
        prom.record_queue_wait(time.perf_counter() - queued_at)
        return self._take()
