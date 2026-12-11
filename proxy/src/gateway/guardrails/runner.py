"""Input guardrail runner (docs/design.md step 5, section 2).

Order: length first (it bounds what the others read; a block skips the rest), then the PII
scan starts on its own thread while injection and banned patterns run inline; a block by
either cancels the scan. The PII scan gets what is left of the `GUARD_TIMEOUT_MS` budget.

PII failure (timeout or Presidio error): `pii_mode` redact or block fail closed (503
`guardrail_unavailable`, Retry-After), flag or off answer with a `timeout` flag (never cached).
A stored banned pattern that cannot compile fails closed too. Policy values come only from
the authenticated tenant's policy argument, never from the request body.
"""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

import structlog

from gateway.api.admin_schemas import PiiMode
from gateway.api.errors import (
    GuardrailBlockedError,
    GuardrailCategory,
    GuardrailUnavailableError,
    OutputBlockedError,
    OverloadedError,
    PromptTooLongError,
)
from gateway.api.schemas import ChatCompletionRequest, ChatMessage
from gateway.auth.tenant_state import TenantPolicy
from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory, GuardResult, combine
from gateway.guardrails.injection import check as check_injection
from gateway.guardrails.limits import BLOCK_LENGTH, BannedPatternError, check_banned, check_length
from gateway.guardrails.pii import (
    PendingScan,
    PiiScan,
)
from gateway.guardrails.text import MAX_SCAN_CHARS

log = structlog.get_logger(__name__)

GUARD_RETRY_AFTER_S: Final = 5
BLOCK_PII: Final = GuardResult(GuardAction.BLOCK, {GuardCategory.PII: GuardAction.BLOCK}, None)
# Scans allowed in flight (one running, the rest waiting for the one worker, ~3 ms each);
# more are shed as overload (ADR-010, ADR-013). One tenant may hold half: 12 >= the default
# rate-limit burst of 10, so an allowed burst sent at once fits. Settings: PII_QUEUE_MAX.
DEFAULT_MAX_QUEUED: Final = 24
TIMEOUT_FLAG: Final = GuardResult(GuardAction.FLAG, {GuardCategory.TIMEOUT: GuardAction.FLAG}, None)
_STRICT_PII_MODES: Final = frozenset({"redact", "block"})
OUTPUT_UNCHECKED: Final = "output-unchecked"
_LABELS: Final = {
    GuardCategory.PII: "pii",
    GuardCategory.PROMPT_INJECTION: "injection",
    GuardCategory.BANNED_PATTERN: "banned",
    GuardCategory.LENGTH: "length",
    GuardCategory.TIMEOUT: "timeout",
}
_PAST: Final = {
    GuardAction.FLAG: "flagged",
    GuardAction.REDACT: "redacted",
    GuardAction.BLOCK: "blocked",
}
# Which category a 403 names when several block (length is a 400 and wins first).
_BLOCK_ORDER: Final = (
    GuardCategory.BANNED_PATTERN,
    GuardCategory.PII,
    GuardCategory.PROMPT_INJECTION,
)


class PiiScanner(Protocol):
    def submit(self, contents: Sequence[str], mode: PiiMode) -> PendingScan: ...

    def busy_for(self) -> float: ...


@dataclass(frozen=True, slots=True)
class OutputScan:
    """The buffered-mode verdict on an answer: the text to deliver (redacted when the tenant's
    mode is redact), an `X-Guardrail` label, and `clean` when a scan ran and found no PII."""

    answer: str = field(repr=False)
    label: str | None
    clean: bool


@dataclass(frozen=True, slots=True)
class GuardOutcome:
    """Combined verdict, the messages to send upstream (redacted when the action is redact)
    and the injection score. Messages hold user text: left out of the repr."""

    result: GuardResult
    messages: tuple[ChatMessage, ...] = field(repr=False)
    injection_score: float

    @property
    def labels(self) -> tuple[str, ...]:
        """Fixed labels such as `pii-redacted`, in category order; empty when allowed."""
        return tuple(
            f"{_LABELS[category]}-{_PAST[action]}"
            for category in GuardCategory
            if (action := self.result.categories.get(category)) is not None
        )

    @property
    def header(self) -> str | None:
        """`X-Guardrail` value such as `pii-redacted,injection-flagged`; None when allowed."""
        return ",".join(self.labels) or None


def raise_if_blocked(outcome: GuardOutcome) -> None:
    categories = outcome.result.categories
    if outcome.result.action is not GuardAction.BLOCK:
        return
    if categories.get(GuardCategory.LENGTH) is GuardAction.BLOCK:
        raise PromptTooLongError
    for category in _BLOCK_ORDER:
        if categories.get(category) is GuardAction.BLOCK:
            raise GuardrailBlockedError(GuardrailCategory(category.value))
    raise RuntimeError("block without a blocking category")  # unreachable: base invariants


class GuardRunner:
    def __init__(
        self, pii: PiiScanner, timeout_s: float, max_queued: int = DEFAULT_MAX_QUEUED
    ) -> None:
        self._pii = pii
        self._timeout_s = timeout_s
        self._max_queued = max_queued
        self._queued = 0  # requests with a scan submitted and not yet answered; loop thread only
        # Fairness (ADR-013): one tenant may hold at most half the slots, so a single noisy
        # tenant always leaves room; two at their share together can still fill the queue.
        self._tenant_share = max(1, max_queued // 2)
        self._by_tenant: dict[str, int] = {}  # tenant -> its share of `_queued`; no zero entries
        # Longest wait for the worker: every scan ahead used its whole budget. A hung worker
        # cannot hold requests longer than this.
        self._queue_wait_s = max_queued * timeout_s

    async def run(
        self, request: ChatCompletionRequest, policy: TenantPolicy, *, tenant: str
    ) -> GuardOutcome:
        """`tenant` is the authenticated tenant's id (never from the body): it keys the share."""
        messages = tuple(request.messages)
        extras = _extra_texts(request)
        length = check_length(request, policy.max_prompt_tokens)
        if sum(len(text) for text in extras) > MAX_SCAN_CHARS:
            length = BLOCK_LENGTH  # stop + response_format are not counted as prompt tokens
        if length.action is GuardAction.BLOCK:
            return GuardOutcome(length, messages, 0.0)
        texts = [m.content for m in messages] + extras
        scanning = policy.pii_mode != "off"  # off: nothing to decide, so no scan and no slot
        pending = self._submit(texts, policy.pii_mode, tenant) if scanning else None
        try:
            injection = check_injection(messages, policy.injection_mode)
            banned = _banned(messages, policy.banned_patterns)
            fast = combine([injection.result, banned])
            if fast.action is GuardAction.BLOCK:
                return GuardOutcome(fast, messages, injection.score)
            scan = (
                None
                if pending is None
                else await self._finish(pending, policy.pii_mode, len(texts))
            )
        finally:
            if pending is not None:
                self._release(tenant)
                _discard(pending.result)  # no-op when it finished
        if not scanning:
            pii = ALLOW
        elif scan is None:
            pii = TIMEOUT_FLAG
        else:
            pii = _pii_result(scan, len(messages), policy.pii_mode)
        combined = combine([fast, pii])
        redacted = combined.redacted_messages
        outgoing = messages if redacted is None else _redact(messages, redacted)
        return GuardOutcome(combined, outgoing, injection.score)

    async def answer_may_have_pii(self, answer: str, *, tenant: str) -> bool:
        """Cache-write output check (ADR-005, design step 12): True when the answer contains
        PII or the scan cannot decide (failed, shed, timed out, longer than the scan limit).
        Detection only (`flag`): it never raises for a strict tenant and redacts nothing; the
        answer has already been delivered. Uses the tenant's share of the queue like `run`."""
        if len(answer) > MAX_SCAN_CHARS:
            return True
        pending = self._submit([answer], "flag", tenant)
        if pending is None:
            return True
        try:
            scan = await self._finish(pending, "flag", 1)
        finally:
            self._release(tenant)
            _discard(pending.result)
        return scan is None or scan.found[0]

    async def check_output(self, answer: str, mode: PiiMode, *, tenant: str) -> OutputScan:
        """Buffered output mode (DA-3): scan the whole answer before delivery, following the
        tenant's `pii_mode` (from the authenticated policy). off: no scan. flag: label only.
        redact: PII replaced by placeholders. block: `OutputBlockedError` (502). When the scan
        cannot decide (failed, shed, timed out, longer than the scan limit) redact and block
        fail closed (503), flag delivers with `output-unchecked`. Same queue share as `run`."""
        unchecked = OutputScan(answer, OUTPUT_UNCHECKED, clean=False)
        if mode == "off":
            return OutputScan(answer, None, clean=False)
        if len(answer) > MAX_SCAN_CHARS:
            _unavailable(mode, "AnswerTooLong")
            return unchecked
        pending = self._submit([answer], mode, tenant)
        if pending is None:
            return unchecked
        try:
            scan = await self._finish(pending, mode, 1)
        finally:
            self._release(tenant)
            _discard(pending.result)
        if scan is None:
            return unchecked
        if not scan.found[0]:
            return OutputScan(answer, None, clean=True)
        if mode == "block":
            raise OutputBlockedError
        if mode == "flag":
            return OutputScan(answer, "output-pii-flagged", clean=False)
        redacted = scan.result.redacted_messages
        if redacted is None or len(redacted) != 1:  # never deliver text we could not redact
            log.warning("guardrail_unavailable", error_class="PiiScanShapeError")
            raise GuardrailUnavailableError(retry_after_s=GUARD_RETRY_AFTER_S)
        return OutputScan(redacted[0], "output-pii-redacted", clean=False)

    def _submit(self, texts: list[str], mode: PiiMode, tenant: str) -> PendingScan | None:
        """None when the queue is full and the mode is lenient (answered with a timeout flag)."""
        if self._pii.busy_for() > self._queue_wait_s:
            # One scan has held the worker longer than anyone may wait: broken, not busy.
            # Fail now instead of queueing more work (and request text) behind it.
            _unavailable(mode, "PiiWorkerStuck")
            return None
        if self._queued >= self._max_queued:
            _shed(mode, "PiiQueueFull")
            return None
        if self._by_tenant.get(tenant, 0) >= self._tenant_share:
            _shed(mode, "PiiTenantShareFull")
            return None
        try:
            pending = self._pii.submit(texts, mode)
        except Exception as exc:  # detector closed or broken: same rule as a failed scan
            _unavailable(mode, type(exc).__name__)
            return None
        self._queued += 1  # released in `run`'s finally, which every submitted scan reaches
        self._by_tenant[tenant] = self._by_tenant.get(tenant, 0) + 1
        return pending

    def _release(self, tenant: str) -> None:
        self._queued -= 1
        left = self._by_tenant[tenant] - 1
        if left:
            self._by_tenant[tenant] = left
        else:
            del self._by_tenant[tenant]  # bounded by in-flight tenants, never by all tenants

    async def _finish(self, pending: PendingScan, mode: PiiMode, expected: int) -> PiiScan | None:
        """The scan, or None (flag `timeout`) when it failed in a lenient mode. Queue wait and
        scan time have separate budgets: waiting behind others is capacity, not failure."""
        started = asyncio.ensure_future(pending.started.wait())
        waiters: set[asyncio.Future[Any]] = {started, pending.result}
        try:  # the result can also end first: cancelled or failed before the job ran
            done, _ = await asyncio.wait(
                waiters,
                timeout=self._queue_wait_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            started.cancel()
        if not done:
            _shed(mode, "PiiQueueWaitTimeout")
            return None
        failure: str
        try:
            async with asyncio.timeout(self._timeout_s):
                scan = await pending.result
        except TimeoutError:
            failure = "TimeoutError"
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise  # the request itself was cancelled
            failure = "PiiScanCancelled"  # the scan was cancelled under us (detector closed)
        except Exception as exc:  # PiiDetectorError, or any scanner bug: same fail-closed rule
            failure = type(exc).__name__
        else:
            if len(scan.found) == expected:
                return scan
            failure = "PiiScanShapeError"  # never guess which text a verdict belongs to
        _unavailable(mode, failure)
        return None


def _unavailable(mode: PiiMode, failure: str) -> None:
    """The PII scan failed: strict modes 503 `guardrail_unavailable`, lenient ones flag."""
    log.warning("guardrail_unavailable", error_class=failure)
    if mode in _STRICT_PII_MODES:
        raise GuardrailUnavailableError(retry_after_s=GUARD_RETRY_AFTER_S)


def _shed(mode: PiiMode, reason: str) -> None:
    """Too busy to scan: strict modes 503 `overloaded` (capacity), lenient ones flag."""
    log.warning("guardrail_overloaded", error_class=reason)
    if mode in _STRICT_PII_MODES:
        raise OverloadedError(retry_after_s=GUARD_RETRY_AFTER_S)


def _extra_texts(request: ChatCompletionRequest) -> list[str]:
    """Other request text the model sees: stop sequences and the response_format JSON
    (schema descriptions). Scanned for PII, never redacted: a finding blocks or flags."""
    stop = request.stop
    texts = [stop] if isinstance(stop, str) else list(stop or [])
    if request.response_format is not None:
        texts.append(json.dumps(request.response_format, ensure_ascii=False))
    return texts


def _pii_result(scan: PiiScan, message_count: int, mode: PiiMode) -> GuardResult:
    in_extras = any(scan.found[message_count:])
    if in_extras and mode in _STRICT_PII_MODES:
        return BLOCK_PII  # placeholders inside a stop sequence or schema would change behaviour
    redacted = scan.result.redacted_messages
    if redacted is None:
        return scan.result
    return GuardResult(scan.result.action, scan.result.categories, redacted[:message_count])


def _banned(messages: Sequence[ChatMessage], patterns: tuple[str, ...]) -> GuardResult:
    try:
        return check_banned(messages, patterns)
    except BannedPatternError:
        log.warning("guardrail_unavailable", error_class="BannedPatternError")
        raise GuardrailUnavailableError(retry_after_s=GUARD_RETRY_AFTER_S) from None


def _discard(scan: "asyncio.Future[PiiScan]") -> None:
    """Cancel a scan nobody needs any more without awaiting it: awaiting could swallow a
    cancellation of the request itself. Its outcome is retrieved so asyncio never logs it."""
    scan.add_done_callback(_retrieve)
    scan.cancel()  # queued: dropped; running: the worker finishes it, nobody waits


def _retrieve(task: "asyncio.Future[PiiScan]") -> None:
    if not task.cancelled():
        task.exception()


def _redact(
    messages: tuple[ChatMessage, ...], redacted: tuple[str, ...]
) -> tuple[ChatMessage, ...]:
    return tuple(
        message.model_copy(update={"content": content})
        for message, content in zip(messages, redacted, strict=True)
    )
