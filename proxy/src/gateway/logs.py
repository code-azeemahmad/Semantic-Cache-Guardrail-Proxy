"""structlog JSON logging (docs/coding-standards.md section 5).

Every record is JSON with level, UTC timestamp and any context bound for the request
(`request_id` now, `tenant_id` from Phase 2). Text-bearing keys are dropped unless
LOG_PROMPTS is on (dev only; config forces it off in prod), so a careless
`log.info(..., prompt=...)` cannot leak prompts or answers.
"""

import logging
import sys
from collections.abc import Mapping, MutableMapping
from typing import Any, TextIO

import structlog

from gateway.config import Settings

TEXT_FIELDS = frozenset({"prompt", "messages", "content", "answer", "completion"})


def drop_text_fields(event: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy without prompt/answer-bearing keys."""
    return {key: value for key, value in event.items() if key not in TEXT_FIELDS}


def _drop_text_processor(
    _logger: Any, _method: str, event: MutableMapping[str, Any]
) -> Mapping[str, Any]:
    return drop_text_fields(event)


def configure_logging(settings: Settings, stream: TextIO | None = None) -> None:
    processors: list[Any] = [structlog.contextvars.merge_contextvars]
    if not settings.log_prompts:
        processors.append(_drop_text_processor)
    processors += [
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.JSONRenderer(),
    ]
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[settings.log_level]
        ),
        logger_factory=structlog.PrintLoggerFactory(file=stream or sys.stdout),
        cache_logger_on_first_use=False,
    )
