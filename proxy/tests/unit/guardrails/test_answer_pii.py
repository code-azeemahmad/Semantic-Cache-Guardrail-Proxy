"""GuardRunner.answer_may_have_pii: the cache-write output check (ADR-005, design step 12).

Detection only: it never raises for a strict tenant and never redacts. Anything it cannot
decide (scan failed, shed, too long) counts as "may have PII", so the answer is not cached.
"""

import pytest

from gateway.guardrails.runner import GuardRunner
from gateway.guardrails.text import MAX_SCAN_CHARS
from tests.fakes.guards import make_guards
from tests.fakes.scanners import BuggyScanner, FailingScanner, FakeScanner, SlowScanner

TENANT = "tenant-a"


@pytest.fixture(scope="module")
def real() -> GuardRunner:
    return make_guards()


async def test_a_clean_answer_has_no_pii(real: GuardRunner) -> None:
    assert await real.answer_may_have_pii("Paris is the capital of France.", tenant=TENANT) is False


@pytest.mark.parametrize(
    "answer",
    ["Write to jane.doe@example.com for help.", "Call me on +1 415 555 0132 tomorrow."],
)
async def test_an_answer_with_pii_may_have_pii(real: GuardRunner, answer: str) -> None:
    assert await real.answer_may_have_pii(answer, tenant=TENANT) is True


@pytest.mark.parametrize("scanner", [FailingScanner(), BuggyScanner()])
async def test_a_failed_scan_counts_as_pii(scanner: FakeScanner) -> None:
    runner = GuardRunner(scanner, timeout_s=0.3)

    assert await runner.answer_may_have_pii("Paris.", tenant=TENANT) is True


async def test_a_timed_out_scan_counts_as_pii() -> None:
    runner = GuardRunner(SlowScanner(delay_s=0.2), timeout_s=0.01)

    assert await runner.answer_may_have_pii("Paris.", tenant=TENANT) is True


async def test_a_full_queue_counts_as_pii_without_raising() -> None:
    scanner = FakeScanner()
    runner = GuardRunner(scanner, timeout_s=0.3, max_queued=0)

    assert await runner.answer_may_have_pii("Paris.", tenant=TENANT) is True
    assert scanner.submitted == 0


async def test_a_stuck_worker_counts_as_pii_without_queueing() -> None:
    scanner = FakeScanner(busy_s=3600.0)
    runner = GuardRunner(scanner, timeout_s=0.3)

    assert await runner.answer_may_have_pii("Paris.", tenant=TENANT) is True
    assert scanner.submitted == 0


async def test_an_answer_longer_than_the_scan_limit_counts_as_pii() -> None:
    scanner = FakeScanner()
    runner = GuardRunner(scanner, timeout_s=0.3)

    assert await runner.answer_may_have_pii("a" * (MAX_SCAN_CHARS + 1), tenant=TENANT) is True
    assert scanner.submitted == 0


async def test_the_slot_is_released_after_the_scan() -> None:
    runner = GuardRunner(FakeScanner(), timeout_s=0.3, max_queued=2)  # tenant share is 1

    for _ in range(3):
        assert await runner.answer_may_have_pii("Paris.", tenant=TENANT) is False


async def test_the_scan_is_detection_only() -> None:
    seen: list[str] = []

    class Recording(FakeScanner):
        async def run(self, contents, mode):  # type: ignore[no-untyped-def]
            seen.append(mode)
            return await super().run(contents, mode)

    runner = GuardRunner(Recording(), timeout_s=0.3)
    await runner.answer_may_have_pii("Paris.", tenant=TENANT)

    assert seen == ["flag"]
