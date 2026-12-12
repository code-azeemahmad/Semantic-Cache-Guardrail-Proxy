"""Scheduler: `python -m gateway.scheduler.run` (T7.3, ADR-003; same image as the proxy).

Two jobs, each run once at start and then every interval:
- `expire_semantic` (every 15 min): delete Qdrant points whose `expires_at` has passed
  (`SemanticCache.delete_expired`). Searches already ignore them; this only frees space.
- `prune_request_log` (daily): delete request-log rows older than 30 days, in batches of
  5,000, one transaction each.

A job that fails or runs past its timeout is logged by error class and retried after a short
backoff (60 s, doubling, capped at its interval), so a store that is not ready at start costs
a minute, not a day; it never stops the other job or the process. The prune stops itself
after a 240 s budget (checked between batches, so the job timeout stays a backstop), logs
what it deleted and runs again 60 s later while rows remain; it pauses between batches so a
large backlog does not monopolize the disk the proxy shares. SIGTERM/SIGINT stop it promptly
(a running job is cancelled). Logs carry job names and counts only.
"""

import asyncio
import signal
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.cache.semantic import SemanticCache
from gateway.config import Settings, get_settings
from gateway.db.repo import prune_requests_batch
from gateway.db.session import build_engine, build_sessionmaker
from gateway.logs import configure_logging

logger = structlog.get_logger(__name__)

EXPIRE_INTERVAL_S: Final = 15 * 60
PRUNE_INTERVAL_S: Final = 24 * 60 * 60
JOB_TIMEOUT_S: Final = 300.0
RETENTION: Final = timedelta(days=30)
PRUNE_BATCH: Final = 5_000  # measured 35-64 ms per DELETE: well inside the 2 s timeout
PRUNE_BUDGET_S: Final = 240.0  # below JOB_TIMEOUT_S: a large backlog ends as done, not failed
PRUNE_PAUSE_S: Final = 0.2  # between batches: leave disk I/O to the live proxy
RETRY_S: Final = 60.0  # after a failure (doubling) or while a prune has rows left
EXPIRE_GRACE_S: Final = 60  # a scheduler clock ahead of the proxy's never removes a live point


@dataclass(frozen=True)
class JobResult:
    count: int  # items removed
    more: bool = False  # stopped early with work left: run again after RETRY_S


@dataclass(frozen=True)
class Job:
    name: str  # a fixed label: it is logged
    interval_s: float
    action: Callable[[], Awaitable[JobResult]]
    timeout_s: float = JOB_TIMEOUT_S
    retry_s: float = RETRY_S

    def __post_init__(self) -> None:
        if self.interval_s <= 0 or self.timeout_s <= 0 or self.retry_s <= 0:
            raise ValueError("interval, timeout and retry must be positive")


def prune_cutoff(now: datetime) -> datetime:
    return now - RETENTION


async def expire_semantic(cache: SemanticCache, now: datetime | None = None) -> JobResult:
    clock = now if now is not None else datetime.now(UTC)
    return JobResult(await cache.delete_expired(now=int(clock.timestamp()) - EXPIRE_GRACE_S))


async def prune_request_log(
    sessions: async_sessionmaker[AsyncSession],
    budget_s: float = PRUNE_BUDGET_S,
    pause_s: float = PRUNE_PAUSE_S,
) -> JobResult:
    cutoff = prune_cutoff(datetime.now(UTC))
    deadline = time.monotonic() + budget_s
    total = 0
    while True:
        async with sessions() as session:
            deleted = await prune_requests_batch(session, cutoff, PRUNE_BATCH)
            await session.commit()
        total += deleted
        if deleted < PRUNE_BATCH:
            return JobResult(total)
        if time.monotonic() >= deadline:
            return JobResult(total, more=True)
        await asyncio.sleep(pause_s)


async def _run_once(job: Job) -> JobResult | None:
    """The job's result, or None if it failed (logged by class)."""
    try:
        async with asyncio.timeout(job.timeout_s):
            result = await job.action()
    except Exception as exc:  # never CancelledError: stop must cancel a running job
        logger.warning("scheduler_job_failed", job=job.name, error_class=type(exc).__name__)
        return None
    logger.info("scheduler_job_done", job=job.name, count=result.count, more=result.more)
    return result


def next_delay(job: Job, result: JobResult | None, failures: int) -> float:
    """Pure: the wait before the next run. `failures` counts consecutive failures so far."""
    if result is None:
        return float(min(job.interval_s, job.retry_s * 2 ** (failures - 1)))
    return job.retry_s if result.more else job.interval_s


async def _loop(job: Job, stop: asyncio.Event) -> None:
    failures = 0
    while not stop.is_set():
        result = await _run_once(job)
        failures = failures + 1 if result is None else 0
        try:
            async with asyncio.timeout(next_delay(job, result, failures)):
                await stop.wait()
        except TimeoutError:
            continue


async def run_jobs(jobs: Sequence[Job], stop: asyncio.Event) -> None:
    """Run every job on its own interval until `stop` is set; a running job is cancelled."""
    tasks = [asyncio.create_task(_loop(job, stop), name=f"job-{job.name}") for job in jobs]
    try:
        await stop.wait()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def main(settings: Settings | None = None) -> None:
    resolved = settings if settings is not None else get_settings()
    configure_logging(resolved)
    if resolved.database_url is None:
        raise SystemExit("DATABASE_URL is not set")
    engine = build_engine(resolved.database_url.get_secret_value())
    cache = SemanticCache.from_url(resolved.qdrant_url, resolved.embed_dim)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    sessions = build_sessionmaker(engine)
    jobs = (
        Job("expire_semantic", EXPIRE_INTERVAL_S, lambda: expire_semantic(cache)),
        Job("prune_request_log", PRUNE_INTERVAL_S, lambda: prune_request_log(sessions)),
    )
    logger.info("scheduler_started")
    try:
        await run_jobs(jobs, stop)
    finally:
        await cache.close()
        await engine.dispose()
        logger.info("scheduler_stopped")


if __name__ == "__main__":
    asyncio.run(main())
