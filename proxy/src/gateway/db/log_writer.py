"""Async batch writer for the request log (docs/design.md section 9, FM-3, T7.2).

Requests hand rows to `enqueue`, which never awaits, so a slow or dead Postgres cannot slow
a request. Rows wait in a bounded buffer (10,000; when full the oldest is dropped and
counted); one background task drains it 100 rows at a time, or every 2 s, whichever comes
first. A failed insert keeps its rows and is retried on the next tick (once per interval,
never in a tight loop), so an outage costs memory up to the bound, then the oldest rows.
A row is removed only after its batch was written; a batch that is resent after an
uncertain failure is harmless because the insert skips request IDs already stored. A batch
the database rejects for its data (a constraint or value error, not an outage) is retried
row by row, and only the rows rejected again are dropped and counted, so one bad row never
holds up every tenant's rows behind it.
`close()` stops the task and flushes what is left within a deadline. Logs carry counts and
error class names only.
"""

import asyncio
import contextlib
import itertools
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from typing import Final

import structlog
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.db.repo import insert_request_rows
from gateway.db.request_row import RequestRow

logger = structlog.get_logger(__name__)

MAX_QUEUE: Final = 10_000
BATCH_SIZE: Final = 100
INTERVAL_S: Final = 2.0
FLUSH_TIMEOUT_S: Final = 5.0

RowSink = Callable[[Sequence[RequestRow]], Awaitable[None]]


class RowsRejectedError(Exception):
    """The database refused the rows themselves (not an outage): retrying the same batch
    would fail forever. Fixed text; the cause is not chained (its text holds row values)."""

    def __init__(self) -> None:
        super().__init__("request-log rows rejected")


def postgres_sink(sessions: async_sessionmaker[AsyncSession]) -> RowSink:
    async def write(rows: Sequence[RequestRow]) -> None:
        try:
            async with sessions() as session:
                await insert_request_rows(session, rows)
                await session.commit()
        except (DataError, IntegrityError):
            raise RowsRejectedError from None

    return write


def _report_death(task: "asyncio.Task[None]") -> None:
    """The drain loop only ends by cancellation; anything else would silently stop the log."""
    if not task.cancelled() and task.exception() is not None:
        logger.error("request_log_writer_died", error_class=type(task.exception()).__name__)


class RequestLogWriter:
    def __init__(
        self,
        sink: RowSink,
        *,
        max_queue: int = MAX_QUEUE,
        batch_size: int = BATCH_SIZE,
        interval_s: float = INTERVAL_S,
        flush_timeout_s: float = FLUSH_TIMEOUT_S,
    ) -> None:
        if max_queue < 1 or batch_size < 1 or interval_s <= 0 or flush_timeout_s <= 0:
            raise ValueError("limits must be positive")
        self._sink = sink
        self._rows: deque[tuple[int, RequestRow]] = deque(maxlen=max_queue)
        self._batch_size = batch_size
        self._interval_s = interval_s
        self._flush_timeout_s = flush_timeout_s
        self._seq = itertools.count(1)
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._failing = False
        self._dropped = 0

    @property
    def pending(self) -> int:
        return len(self._rows)

    def enqueue(self, row: RequestRow) -> None:
        if self._closed:
            self._dropped += 1
            return
        if len(self._rows) == self._rows.maxlen:
            self._dropped += 1  # the append below evicts the oldest row
        self._rows.append((next(self._seq), row))
        if len(self._rows) >= self._batch_size:
            self._wake.set()

    def start(self) -> None:
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._run(), name="request-log-writer")
            self._task.add_done_callback(_report_death)

    async def close(self) -> None:
        """Stop the task and flush, all within one deadline; what is left is dropped."""
        self._closed = True
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._flush_timeout_s):
                if self._task is not None:
                    self._task.cancel()
                    await asyncio.gather(self._task, return_exceptions=True)
                await self._drain()
        self._dropped += len(self._rows)
        self._rows.clear()
        self._report_drops()

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._interval_s):
                    await self._wake.wait()
            self._wake.clear()
            if not await self._drain():
                await asyncio.sleep(self._interval_s)  # back off: no tight loop on a dead sink

    async def _drain(self) -> bool:
        """Write everything buffered, batch by batch; False when a batch failed."""
        self._report_drops()
        while self._rows:
            batch = list(itertools.islice(self._rows, self._batch_size))
            try:
                await self._sink([row for _, row in batch])
            except RowsRejectedError:
                if not await self._one_by_one(batch):
                    return False
            except Exception as exc:  # never CancelledError: close() must stop the task
                if not self._failing:
                    self._failing = True
                    logger.warning("request_log_write_failed", error_class=type(exc).__name__)
                return False
            if self._failing:
                self._failing = False
                logger.info("request_log_recovered")
            last = batch[-1][0]
            while self._rows and self._rows[0][0] <= last:  # rows evicted meanwhile are gone
                self._rows.popleft()
        return True

    async def _one_by_one(self, batch: list[tuple[int, RequestRow]]) -> bool:
        """Write a rejected batch row by row; drop the rows rejected again. False if the
        database became unreachable meanwhile (the rest stay buffered)."""
        rejected = 0
        for _, row in batch:
            try:
                await self._sink([row])
            except RowsRejectedError:
                rejected += 1
            except Exception as exc:
                if not self._failing:
                    self._failing = True
                    logger.warning("request_log_write_failed", error_class=type(exc).__name__)
                return False  # the whole batch stays buffered; written rows are skipped later
        if rejected:
            logger.warning("request_log_rows_rejected", count=rejected)
        return True

    def _report_drops(self) -> None:
        if self._dropped:
            logger.warning("request_log_dropped", count=self._dropped)
            self._dropped = 0
