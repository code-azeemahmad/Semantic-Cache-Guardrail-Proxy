"""Scheduler loop (T7.3, ADR-003): each job runs at start, then every interval; a failing or
hanging job is logged and retried next time without stopping the others; stop is prompt."""

import asyncio
import io
import json
from datetime import UTC, datetime, timedelta

import pytest

from gateway.config import Settings
from gateway.logs import configure_logging
from gateway.scheduler.run import (
    EXPIRE_GRACE_S,
    RETENTION,
    Job,
    JobResult,
    expire_semantic,
    next_delay,
    prune_cutoff,
    run_jobs,
)


@pytest.fixture
def logs() -> io.StringIO:
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    return stream


def events(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.startswith("{")]


class Counter:
    def __init__(self, result: int = 0, error: Exception | None = None, hang: bool = False):
        self.calls = 0
        self.result = result
        self.error = error
        self.hang = hang

    async def __call__(self) -> JobResult:
        self.calls += 1
        if self.hang:
            await asyncio.sleep(3600)
        if self.error is not None:
            raise self.error
        return JobResult(self.result)


async def run_for(seconds: float, *jobs: Job) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(run_jobs(jobs, stop))
    await asyncio.sleep(seconds)
    stop.set()
    async with asyncio.timeout(1):
        await task


async def test_each_job_runs_at_start_then_every_interval(logs: io.StringIO) -> None:
    fast, slow = Counter(3), Counter()
    await run_for(0.25, Job("fast", 0.1, fast), Job("slow", 60, slow))
    assert 2 <= fast.calls <= 4
    assert slow.calls == 1
    done = [e for e in events(logs) if e["event"] == "scheduler_job_done" and e["job"] == "fast"]
    assert done and done[0]["count"] == 3


async def test_a_failing_job_is_logged_and_does_not_stop_the_others(logs: io.StringIO) -> None:
    broken = Counter(error=ConnectionRefusedError("db at 10.0.0.5 is down"))
    healthy = Counter()
    await run_for(0.25, Job("broken", 0.1, broken, retry_s=0.05), Job("healthy", 0.1, healthy))
    assert broken.calls >= 2 and healthy.calls >= 2
    failed = [e for e in events(logs) if e["event"] == "scheduler_job_failed"]
    assert failed[0]["job"] == "broken"
    assert failed[0]["error_class"] == "ConnectionRefusedError"
    assert "10.0.0.5" not in logs.getvalue()


async def test_a_hanging_job_times_out_and_runs_again(logs: io.StringIO) -> None:
    stuck = Counter(hang=True)
    await run_for(0.35, Job("stuck", 0.1, stuck, timeout_s=0.05, retry_s=0.05))
    assert stuck.calls >= 2
    failed = [e for e in events(logs) if e["event"] == "scheduler_job_failed"]
    assert failed[0]["error_class"] == "TimeoutError"


async def test_stop_interrupts_a_running_job() -> None:
    stuck = Counter(hang=True)
    started = asyncio.get_running_loop().time()
    await run_for(0.05, Job("stuck", 60, stuck, timeout_s=60))
    assert asyncio.get_running_loop().time() - started < 1


def test_the_prune_cutoff_is_thirty_days_back() -> None:
    now = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
    assert RETENTION == timedelta(days=30)
    assert prune_cutoff(now) == datetime(2026, 11, 12, 3, 0, tzinfo=UTC)


def test_job_rejects_bad_settings() -> None:
    with pytest.raises(ValueError):
        Job("x", 0, Counter())
    with pytest.raises(ValueError):
        Job("x", 1, Counter(), timeout_s=0)


def test_next_delay_backs_off_after_failures_and_hurries_when_work_is_left() -> None:
    job = Job("x", 86_400, Counter(), retry_s=60)
    assert next_delay(job, JobResult(5), 0) == 86_400
    assert next_delay(job, JobResult(5, more=True), 0) == 60
    assert [next_delay(job, None, n) for n in (1, 2, 3)] == [60, 120, 240]
    assert next_delay(job, None, 20) == 86_400  # capped at the interval


async def test_a_failure_at_start_is_retried_soon_not_after_a_whole_interval() -> None:
    flaky = Counter(error=ConnectionRefusedError("not ready"))

    async def first_fails() -> JobResult:
        if flaky.calls == 0:
            flaky.calls += 1
            raise ConnectionRefusedError("not ready")
        flaky.calls += 1
        return JobResult(1)

    await run_for(0.2, Job("startup", 3600, first_fails, retry_s=0.05))
    assert flaky.calls == 2


class FakeCache:
    def __init__(self) -> None:
        self.nows: list[int] = []

    async def delete_expired(self, *, now: int) -> int:
        self.nows.append(now)
        return 4


async def test_expiry_runs_a_grace_period_behind_the_clock() -> None:
    cache = FakeCache()
    clock = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
    result = await expire_semantic(cache, now=clock)  # type: ignore[arg-type]
    assert result == JobResult(4)
    assert cache.nows == [int(clock.timestamp()) - EXPIRE_GRACE_S]
    assert EXPIRE_GRACE_S == 60
