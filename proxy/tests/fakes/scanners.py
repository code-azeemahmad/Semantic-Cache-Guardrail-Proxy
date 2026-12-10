"""Fake PII scanners with the detector's `submit` shape: queue wait, then a scripted scan."""

import asyncio
from collections.abc import Sequence

from gateway.guardrails.base import ALLOW
from gateway.guardrails.pii import PendingScan, PiiDetectorError, PiiScan


class FakeScanner:
    """Clean result. `queue_s`: time before the scan "starts" (waiting for the worker)."""

    def __init__(self, queue_s: float = 0.0, busy_s: float = 0.0) -> None:
        self.queue_s = queue_s
        self.busy_s = busy_s
        self.submitted = 0
        self.cancelled = False
        self.finished = False

    def submit(self, contents: Sequence[str], mode: str) -> PendingScan:
        self.submitted += 1
        started = asyncio.Event()

        async def go() -> PiiScan:
            await asyncio.sleep(self.queue_s)
            started.set()
            result = await self.run(contents, mode)
            self.finished = True
            return result

        future = asyncio.ensure_future(go())
        future.add_done_callback(self._record_cancel)  # also when cancelled before it ran
        return PendingScan(started, future)

    def busy_for(self) -> float:
        return self.busy_s

    def _record_cancel(self, future: "asyncio.Future[PiiScan]") -> None:
        self.cancelled = self.cancelled or future.cancelled()

    async def run(self, contents: Sequence[str], mode: str) -> PiiScan:
        return PiiScan(ALLOW, tuple(() for _ in contents), tuple(False for _ in contents))


class SlowScanner(FakeScanner):
    def __init__(self, delay_s: float, queue_s: float = 0.0) -> None:
        super().__init__(queue_s)
        self.delay_s = delay_s

    async def run(self, contents: Sequence[str], mode: str) -> PiiScan:
        await asyncio.sleep(self.delay_s)
        return await super().run(contents, mode)


class FailingScanner(FakeScanner):
    async def run(self, contents: Sequence[str], mode: str) -> PiiScan:
        raise PiiDetectorError("RuntimeError")


class BuggyScanner(FakeScanner):
    async def run(self, contents: Sequence[str], mode: str) -> PiiScan:
        raise KeyError("bug")
