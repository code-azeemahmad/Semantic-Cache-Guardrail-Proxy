"""Buffered output mode (docs/design.md section 7, DA-3): inspect the whole answer before
delivery. Pure of HTTP: the orchestrator builds the response from what this returns.

Blank answer: 502 `upstream_error`. Truncated (`finish_reason` other than stop): delivered with
`output-incomplete`. PII: per the tenant's `pii_mode` (`GuardRunner.check_output`). A refusal is
a legitimate answer. Nothing here logs or returns answer text except `Inspected.content`.
"""

import time
from collections.abc import Iterator
from dataclasses import dataclass, field

import structlog

from gateway.api.admin_schemas import PiiMode
from gateway.api.errors import UpstreamError
from gateway.cache.exact import CachedAnswer, CachedUsage
from gateway.cache.replay import replay_events
from gateway.guardrails.output import delivery_verdict
from gateway.guardrails.runner import GuardRunner
from gateway.providers.base import ChatResult

logger = structlog.get_logger(__name__)

_PII_LABELS = frozenset({"output-pii-redacted", "output-pii-flagged"})


@dataclass(frozen=True, slots=True)
class Inspected:
    """What to deliver (`content`, redacted when the mode is redact) and how to label it.
    `clean`: a scan ran and found no PII, so the cache write need not scan again."""

    content: str = field(repr=False)
    labels: tuple[str, ...]
    clean: bool

    @property
    def has_pii(self) -> bool:
        return any(label in _PII_LABELS for label in self.labels)


async def inspect_answer(
    guards: GuardRunner, result: ChatResult, *, pii_mode: PiiMode, tenant: str
) -> Inspected:
    verdict = delivery_verdict(result.content, result.finish_reason)
    if verdict.error:
        logger.warning("output_empty")
        raise UpstreamError
    scan = await guards.check_output(result.content, pii_mode, tenant=tenant)
    labels = (*verdict.labels, *((scan.label,) if scan.label else ()))
    return Inspected(scan.answer, labels, scan.clean)


def merge_header(existing: str | None, labels: tuple[str, ...]) -> str | None:
    """`X-Guardrail`: the input labels first, then the output ones; None when there are none."""
    return ",".join([*([existing] if existing else []), *labels]) or None


def sse_events(
    inspected: Inspected,
    result: ChatResult,
    completion_id: str,
    model: str,
    *,
    include_usage: bool,
) -> Iterator[str]:
    """The inspected answer as the stream the client asked for, with its real finish reason.
    Usage is sent only when the upstream reported it."""
    usage = result.usage
    answer = CachedAnswer(
        answer=inspected.content,
        model=model,
        usage=CachedUsage(
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
        ),
        created_at=int(time.time()),
    )
    return replay_events(
        answer,
        completion_id,
        model,
        answer.created_at,
        include_usage=include_usage and usage is not None,
        finish_reason=result.finish_reason or "stop",
    )
