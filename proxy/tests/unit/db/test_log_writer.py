"""Batch request-log writer (T7.2, docs/design.md section 9, FM-3): bounded buffer, drops
the oldest when full, drains 100 rows or every interval, keeps rows on failure, flushes on
close. `enqueue` never awaits, so a dead Postgres cannot slow a request."""

import asyncio
import contextlib
import io
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

import pytest

from gateway.config import Settings
from gateway.db.log_writer import RequestLogWriter, RowsRejectedError
from gateway.db.request_row import RequestRow
from gateway.logs import configure_logging

BASE = RequestRow(
    request_id=uuid.UUID(int=0),
    client_request_id=None,
    tenant_id=uuid.UUID(int=1),
    api_key_id=uuid.UUID(int=2),
    created_at=datetime(2026, 12, 12, tzinfo=UTC),
    model_requested="default",
    model_used="m",
    cache_status="miss",
    similarity=None,
    status_code=200,
    outcome="ok",
    stream=False,
    latency_ms=5,
    ttft_ms=None,
    queue_wait_ms=0,
    tokens_in=1,
    tokens_out=1,
    guardrail_flags={},
    error_code=None,
)


def row(n: int) -> RequestRow:
    return replace(BASE, request_id=uuid.UUID(int=n + 100))


def numbers(rows: Sequence[RequestRow]) -> list[int]:
    return [r.request_id.int - 100 for r in rows]


@dataclass
class Sink:
    batches: list[list[RequestRow]] = field(default_factory=list)
    fail: bool = False
    attempts: int = 0
    hang: bool = False

    async def __call__(self, rows: Sequence[RequestRow]) -> None:
        self.attempts += 1
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail:
            raise ConnectionRefusedError("postgres is down")
        self.batches.append(list(rows))

    @property
    def written(self) -> list[int]:
        return [n for batch in self.batches for n in numbers(batch)]


async def until(predicate: Callable[[], bool], timeout_s: float = 2.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not predicate():  # noqa: ASYNC110 - polls state owned by the writer's own task
            await asyncio.sleep(0.005)


@pytest.fixture
def logs() -> io.StringIO:
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    return stream


def events(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.startswith("{")]


async def test_enqueue_is_synchronous_and_rows_wait_for_the_interval() -> None:
    sink = Sink()
    writer = RequestLogWriter(sink, interval_s=0.2)
    writer.start()
    writer.enqueue(row(1))
    await asyncio.sleep(0.05)
    assert sink.batches == []  # below a batch: wait for the interval
    await until(lambda: sink.written == [1])
    await writer.close()


async def test_a_full_batch_is_written_at_once() -> None:
    sink = Sink()
    writer = RequestLogWriter(sink, batch_size=10, interval_s=60)
    writer.start()
    for n in range(10):
        writer.enqueue(row(n))
    await until(lambda: sink.written == list(range(10)))
    assert len(sink.batches) == 1
    await writer.close()


async def test_a_backlog_is_written_in_batches() -> None:
    sink = Sink()
    writer = RequestLogWriter(sink, batch_size=100, interval_s=0.05)
    for n in range(250):
        writer.enqueue(row(n))
    writer.start()
    await until(lambda: len(sink.written) == 250)
    assert [len(b) for b in sink.batches] == [100, 100, 50]
    assert writer.pending == 0
    await writer.close()


async def test_a_full_buffer_drops_the_oldest_rows(logs: io.StringIO) -> None:
    sink = Sink()
    writer = RequestLogWriter(sink, max_queue=5, batch_size=100, interval_s=0.05)
    for n in range(8):
        writer.enqueue(row(n))
    assert writer.pending == 5
    writer.start()
    await until(lambda: sink.written == [3, 4, 5, 6, 7])
    await writer.close()
    dropped = [e for e in events(logs) if e["event"] == "request_log_dropped"]
    assert [e["count"] for e in dropped] == [3]


async def test_rows_are_kept_while_the_sink_fails_and_written_once_it_recovers(
    logs: io.StringIO,
) -> None:
    sink = Sink(fail=True)
    writer = RequestLogWriter(sink, interval_s=0.02)
    writer.start()
    for n in range(3):
        writer.enqueue(row(n))
    await until(lambda: sink.attempts >= 3)
    assert writer.pending == 3
    sink.fail = False
    await until(lambda: sink.written == [0, 1, 2])
    await writer.close()
    names = [e["event"] for e in events(logs)]
    assert names.count("request_log_write_failed") == 1  # once per outage, not per attempt
    assert names.count("request_log_recovered") == 1
    failed = next(e for e in events(logs) if e["event"] == "request_log_write_failed")
    assert failed["error_class"] == "ConnectionRefusedError"
    assert "postgres is down" not in logs.getvalue()


async def test_a_failing_sink_is_retried_once_per_interval_not_in_a_tight_loop() -> None:
    sink = Sink(fail=True)
    writer = RequestLogWriter(sink, batch_size=1, interval_s=0.1)
    writer.start()
    for n in range(5):
        writer.enqueue(row(n))  # a full batch wakes the writer at once
    await asyncio.sleep(0.35)
    assert sink.attempts <= 5
    await writer.close()


async def test_rows_evicted_during_a_failed_write_are_not_lost_twice() -> None:
    sink = Sink(fail=True)
    writer = RequestLogWriter(sink, max_queue=3, interval_s=0.02)
    writer.start()
    for n in range(3):
        writer.enqueue(row(n))
    await until(lambda: sink.attempts >= 1)
    writer.enqueue(row(3))  # evicts row 0
    sink.fail = False
    await until(lambda: sink.written == [1, 2, 3])
    await writer.close()


async def test_close_flushes_what_is_left() -> None:
    sink = Sink()
    writer = RequestLogWriter(sink, interval_s=60)
    writer.start()
    for n in range(4):
        writer.enqueue(row(n))
    await writer.close()
    assert sink.written == [0, 1, 2, 3]


async def test_close_gives_up_after_its_deadline(logs: io.StringIO) -> None:
    sink = Sink(hang=True)
    writer = RequestLogWriter(sink, interval_s=60, flush_timeout_s=0.1)
    writer.start()
    writer.enqueue(row(1))
    async with asyncio.timeout(1):
        await writer.close()
    dropped = [e for e in events(logs) if e["event"] == "request_log_dropped"]
    assert [e["count"] for e in dropped] == [1]


async def test_rows_after_close_are_dropped() -> None:
    sink = Sink()
    writer = RequestLogWriter(sink, interval_s=60)
    writer.start()
    await writer.close()
    writer.enqueue(row(1))
    assert writer.pending == 0
    assert sink.written == []


async def test_close_without_start_still_flushes() -> None:
    sink = Sink()
    writer = RequestLogWriter(sink)
    writer.enqueue(row(1))
    await writer.close()
    assert sink.written == [1]


@dataclass
class PickySink:
    """Rejects any batch holding a row in `bad`, as Postgres rejects a whole INSERT."""

    bad: set[int]
    written: list[int] = field(default_factory=list)

    async def __call__(self, rows: Sequence[RequestRow]) -> None:
        if self.bad & set(numbers(rows)):
            raise RowsRejectedError
        self.written.extend(numbers(rows))


async def test_a_rejected_row_is_dropped_alone_and_the_rest_are_written(
    logs: io.StringIO,
) -> None:
    sink = PickySink(bad={2})
    writer = RequestLogWriter(sink, interval_s=0.02)
    writer.start()
    for n in range(5):
        writer.enqueue(row(n))
    await until(lambda: sink.written == [0, 1, 3, 4])
    for n in range(5, 7):
        writer.enqueue(row(n))  # the queue is not stuck behind the bad row
    await until(lambda: sink.written[-2:] == [5, 6])
    await writer.close()
    rejected = [e for e in events(logs) if e["event"] == "request_log_rows_rejected"]
    assert [e["count"] for e in rejected] == [1]


@dataclass
class SlowToCancelSink:
    """A sink whose cleanup after cancellation takes a while (a session reset in a brownout)."""

    async def __call__(self, rows: Sequence[RequestRow]) -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(asyncio.sleep(0.5))


async def test_close_counts_cancelling_the_task_against_its_deadline() -> None:
    writer = RequestLogWriter(SlowToCancelSink(), batch_size=1, interval_s=60, flush_timeout_s=0.2)
    writer.start()
    writer.enqueue(row(1))
    await asyncio.sleep(0.05)  # the task is inside the sink
    started = asyncio.get_running_loop().time()
    await writer.close()
    assert asyncio.get_running_loop().time() - started < 0.45


async def test_a_dying_writer_task_is_logged(logs: io.StringIO) -> None:
    writer = RequestLogWriter(Sink())

    async def broken() -> None:
        raise RuntimeError("bug")

    writer._run = broken  # type: ignore[method-assign]
    writer.start()
    await asyncio.sleep(0.01)
    await writer.close()
    died = [e for e in events(logs) if e["event"] == "request_log_writer_died"]
    assert [e["error_class"] for e in died] == ["RuntimeError"]
