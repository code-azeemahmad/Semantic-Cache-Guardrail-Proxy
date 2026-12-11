"""GuardRunner.check_output: the buffered-mode output check before delivery (T6.5, DA-3).

It follows the tenant's `pii_mode`: redact replaces, block raises `output_blocked`, flag only
labels, off does not scan. A scan that cannot decide fails closed for redact and block (503) and
is labelled `output-unchecked` for flag. Answers are never logged.
"""

import pytest

from gateway.api.errors import GuardrailUnavailableError, OutputBlockedError, OverloadedError
from gateway.guardrails.runner import GuardRunner, OutputScan
from gateway.guardrails.text import MAX_SCAN_CHARS
from tests.fakes.guards import make_guards
from tests.fakes.scanners import BuggyScanner, FailingScanner, FakeScanner, SlowScanner

TENANT = "tenant-a"
CLEAN = "Paris is the capital of France."
DIRTY = "Write to jane.doe@example.com for help."


@pytest.fixture(scope="module")
def real() -> GuardRunner:
    return make_guards()


class TestWithTheRealDetector:
    async def test_a_clean_answer_passes_untouched_in_every_scanning_mode(
        self, real: GuardRunner
    ) -> None:
        for mode in ("redact", "block", "flag"):
            scan = await real.check_output(CLEAN, mode, tenant=TENANT)  # type: ignore[arg-type]
            assert scan == OutputScan(CLEAN, None, clean=True)

    async def test_redact_replaces_the_pii_and_labels_it(self, real: GuardRunner) -> None:
        scan = await real.check_output(DIRTY, "redact", tenant=TENANT)
        assert "jane.doe@example.com" not in scan.answer
        assert "<EMAIL_ADDRESS>" in scan.answer
        assert (scan.label, scan.clean) == ("output-pii-redacted", False)

    async def test_flag_keeps_the_answer_and_labels_it(self, real: GuardRunner) -> None:
        scan = await real.check_output(DIRTY, "flag", tenant=TENANT)
        assert (scan.answer, scan.label, scan.clean) == (DIRTY, "output-pii-flagged", False)

    async def test_block_raises_without_echoing_the_answer(self, real: GuardRunner) -> None:
        with pytest.raises(OutputBlockedError) as caught:
            await real.check_output(DIRTY, "block", tenant=TENANT)
        assert "jane.doe" not in str(caught.value)
        assert caught.value.status_code == 502
        assert caught.value.code == "output_blocked"

    async def test_off_does_not_scan(self, real: GuardRunner) -> None:
        scan = await real.check_output(DIRTY, "off", tenant=TENANT)
        assert (scan.answer, scan.label, scan.clean) == (DIRTY, None, False)


class TestWhenTheScanCannotDecide:
    @pytest.mark.parametrize("scanner", [FailingScanner(), BuggyScanner()])
    @pytest.mark.parametrize("mode", ["redact", "block"])
    async def test_strict_modes_fail_closed(self, scanner: FakeScanner, mode: str) -> None:
        runner = GuardRunner(scanner, timeout_s=0.3)
        with pytest.raises(GuardrailUnavailableError):
            await runner.check_output(CLEAN, mode, tenant=TENANT)  # type: ignore[arg-type]

    async def test_a_timeout_in_a_strict_mode_fails_closed(self) -> None:
        runner = GuardRunner(SlowScanner(delay_s=0.2), timeout_s=0.01)
        with pytest.raises(GuardrailUnavailableError):
            await runner.check_output(CLEAN, "redact", tenant=TENANT)

    async def test_a_full_queue_in_a_strict_mode_is_overload(self) -> None:
        runner = GuardRunner(FakeScanner(), timeout_s=0.3, max_queued=0)
        with pytest.raises(OverloadedError):
            await runner.check_output(CLEAN, "block", tenant=TENANT)

    async def test_an_answer_too_long_to_scan_fails_closed_in_a_strict_mode(self) -> None:
        scanner = FakeScanner()
        runner = GuardRunner(scanner, timeout_s=0.3)
        with pytest.raises(GuardrailUnavailableError):
            await runner.check_output("a" * (MAX_SCAN_CHARS + 1), "redact", tenant=TENANT)
        assert scanner.submitted == 0

    @pytest.mark.parametrize(
        "scanner", [FailingScanner(), BuggyScanner(), SlowScanner(delay_s=0.2)]
    )
    async def test_flag_mode_delivers_and_labels_it_unchecked(self, scanner: FakeScanner) -> None:
        runner = GuardRunner(scanner, timeout_s=0.05)
        scan = await runner.check_output(CLEAN, "flag", tenant=TENANT)
        assert (scan.answer, scan.label, scan.clean) == (CLEAN, "output-unchecked", False)

    async def test_flag_mode_with_a_too_long_answer_is_unchecked(self) -> None:
        runner = GuardRunner(FakeScanner(), timeout_s=0.3)
        scan = await runner.check_output("a" * (MAX_SCAN_CHARS + 1), "flag", tenant=TENANT)
        assert scan.label == "output-unchecked"


async def test_it_uses_the_tenants_share_of_the_queue_and_releases_it() -> None:
    runner = GuardRunner(FakeScanner(), timeout_s=0.3, max_queued=2)  # a tenant may hold 1
    for _ in range(3):
        assert (await runner.check_output(CLEAN, "redact", tenant=TENANT)).clean is True


async def test_a_redaction_that_cannot_be_applied_fails_closed() -> None:
    from gateway.guardrails.base import GuardAction, GuardCategory, GuardResult
    from gateway.guardrails.pii import PiiScan

    class FoundButNotRedacted(FakeScanner):
        async def run(self, contents, mode):  # type: ignore[no-untyped-def]
            flag = GuardResult(GuardAction.FLAG, {GuardCategory.PII: GuardAction.FLAG}, None)
            return PiiScan(flag, (True,))

    runner = GuardRunner(FoundButNotRedacted(), timeout_s=0.3)
    with pytest.raises(GuardrailUnavailableError):
        await runner.check_output(DIRTY, "redact", tenant=TENANT)
