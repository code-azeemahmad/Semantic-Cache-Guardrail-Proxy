"""structlog JSON logging (docs/coding-standards.md section 5, docs/security.md section 4).

Every record is JSON with level, UTC timestamp and any context bound for the request
(`request_id` now, `tenant_id` from Phase 2). Standard-library `logging` (uvicorn, asyncio,
httpx and other libraries) is routed through the same pipeline.

Unless LOG_PROMPTS is on (dev only; config forces it off in prod), `sanitize` makes a
careless log call unable to leak prompts, answers, keys or PII:

- only keys in SAFE_FIELDS are kept, and only with scalar values; the names of dropped
  keys are listed in `dropped_fields` so the omission is visible;
- exceptions (`exc_info`, or an exception passed as any value) become `error_class`;
- the event must be a snake_case constant, otherwise it becomes `invalid_event`
  (f-strings and %-style arguments put text there);
- string values must be short identifier-like tokens (SAFE_VALUE), so an allowed key such
  as `model` cannot carry free text either;
- stdlib records keep their message only if its template (before %-args) is one of
  SAFE_STDLIB_MESSAGES, uvicorn's fixed lifecycle lines; anything else, including
  uvicorn's WebSocket lines (client address, query string) and lifespan tracebacks, is
  `stdlib_log` plus the logger name. uvicorn's access logger is disabled:
  `RequestIdMiddleware` writes `request_completed` instead.

Never add `format_exc_info`, `dict_tracebacks` or an exception renderer to this pipeline:
tracebacks carry exception text.
"""

import logging
import re
import sys
from collections.abc import Mapping, MutableMapping
from typing import Any, TextIO, cast

import structlog

from gateway.config import Settings

SAFE_FIELDS = frozenset(
    {
        "event",
        "level",
        "timestamp",
        "logger",
        "request_id",
        "client_request_id",
        "tenant_id",
        "key_id",
        "method",
        "path",
        "status",
        "duration_ms",
        "latency_ms",
        "ttft_ms",
        "error_class",
        "error_code",
        "guardrail",  # fixed labels such as "pii-redacted"
        "response_started",
        "model",
        "failed_model",  # route_fallback: config model names only
        "fallback_model",
        "outcome",
        "cache_status",
        "cache_ns",  # bounded int (tenant cache namespace)
        "similarity",
        "attempt",
        "breaker_state",
        "dropped_fields",
        "count",  # request_log_dropped, scheduler_job_done: an int
        "job",  # scheduler job name: a fixed label
        "more",  # scheduler_job_done: bool, work left
        "age_s",  # key_served_stale / tenant_served_stale: int seconds (ADR-017)
        "admission_reason",  # admission_rejected: queue_full / queue_full_early / queue_timeout
        # (ADR-018). Never a generic `reason`: any later log call could put a digest in it.
    }
)
SAFE_EVENT = re.compile(r"[a-z][a-z0-9_.]*")
SAFE_VALUE = re.compile(r"[A-Za-z0-9_.:/{}\-]{1,128}")
REDACTED = "<redacted>"
API_KEY_MARKER = "sk-"  # gateway.auth.keys.KEY_PREFIX; logs.py stays import-free of auth
SAFE_STDLIB_MESSAGES = frozenset(
    {
        "Started server process [%d]",
        "Finished server process [%d]",
        "Waiting for application startup.",
        "Application startup complete.",
        "Application startup failed. Exiting.",
        "Waiting for application shutdown.",
        "Application shutdown complete.",
        "Application shutdown failed. Exiting.",
        "Shutting down",
        "Uvicorn running on %s://%s:%d (Press CTRL+C to quit)",
        "Uvicorn running on %s://[%s]:%d (Press CTRL+C to quit)",
    }
)
DROPPED_STDLIB_LOGGERS = frozenset({"uvicorn.access"})
# Libraries that put user text into log messages (Presidio logs context words and failed IBAN
# candidates): disabled unless LOG_PROMPTS, so no record exists for any handler to see.
TEXT_BEARING_LOGGERS = frozenset({"presidio-analyzer", "presidio-anonymizer", "decision_process"})
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
SCALARS = (str, int, float, bool, type(None))
_HANDLER_MARK = "_gateway_log_handler"


def sanitize(_logger: Any, _method: str, event: MutableMapping[str, Any]) -> dict[str, Any]:
    """Reduce a record to known-safe fields (see module docstring). Returns a new dict."""
    record = event.get("_record")
    from_stdlib = event.get("_from_structlog") is False
    clean: dict[str, Any] = {}
    dropped: list[str] = []
    error_class = _error_class(event.get("exc_info"))
    for key, value in event.items():
        if key in ("_record", "_from_structlog", "exc_info", "stack_info"):
            continue
        if isinstance(value, BaseException):
            error_class = error_class or type(value).__name__
            continue
        if key == "event" or (key in SAFE_FIELDS and _safe_value(value)):
            clean[key] = value
        elif key in SAFE_FIELDS and isinstance(value, str):
            clean[key] = REDACTED  # known field, free-text value
            dropped.append(key)
        else:
            dropped.append(key)
    if from_stdlib and isinstance(record, logging.LogRecord):
        clean["logger"] = record.name
        if record.msg not in SAFE_STDLIB_MESSAGES:
            clean["event"] = "stdlib_log"
    elif not SAFE_EVENT.fullmatch(str(clean.get("event", ""))):
        clean["event"] = "invalid_event"
    if error_class:
        clean.setdefault("error_class", error_class)
    if dropped:
        clean["dropped_fields"] = sorted(dropped)
    return clean


def _safe_value(value: Any) -> bool:
    if isinstance(value, str):
        # API keys (and their display prefixes) match SAFE_VALUE; never let one through.
        return SAFE_VALUE.fullmatch(value) is not None and API_KEY_MARKER not in value
    return isinstance(value, SCALARS)


def _error_class(exc_info: Any) -> str | None:
    if isinstance(exc_info, BaseException):
        return type(exc_info).__name__
    if isinstance(exc_info, tuple) and exc_info and isinstance(exc_info[0], type):
        return exc_info[0].__name__
    if exc_info is True:
        current = sys.exc_info()[0]
        return current.__name__ if current is not None else None
    return None


def _not_an_access_line(record: logging.LogRecord) -> bool:
    """Handler filter: uvicorn's access lines (IP, query string) are never written."""
    return record.name not in DROPPED_STDLIB_LOGGERS


def _add_logger_name(
    _logger: Any, _method: str, event: MutableMapping[str, Any]
) -> Mapping[str, Any]:
    record = event.get("_record")
    if isinstance(record, logging.LogRecord):
        event.setdefault("logger", record.name)
    return event


class _CurrentStdout:
    """File-like object that writes to whatever `sys.stdout` is now (test runners swap it),
    so structlog and stdlib records always land in the same place."""

    def write(self, text: str) -> int:
        return sys.stdout.write(text)

    def flush(self) -> None:
        sys.stdout.flush()


class _StdoutHandler(logging.StreamHandler[TextIO]):
    """Writes to the current `sys.stdout` (test runners swap it) unless given a stream."""

    def __init__(self, stream: TextIO | None) -> None:
        super().__init__()
        self._fixed = stream

    @property
    def stream(self) -> TextIO:
        return self._fixed or sys.stdout

    @stream.setter
    def stream(self, _value: TextIO) -> None:
        pass  # StreamHandler.__init__ assigns sys.stderr; the property decides instead


def configure_logging(settings: Settings, stream: TextIO | None = None) -> None:
    level = logging.getLevelNamesMapping()[settings.log_level]
    filters: list[Any] = [] if settings.log_prompts else [sanitize]
    common: list[Any] = [
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.JSONRenderer(),
    ]
    structlog.configure(
        processors=[structlog.contextvars.merge_contextvars, *filters, *common],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=stream or cast(TextIO, _CurrentStdout())),
        cache_logger_on_first_use=False,
    )
    _route_stdlib_logging(level, filters, common, stream)
    for name in TEXT_BEARING_LOGGERS:
        logging.getLogger(name).disabled = not settings.log_prompts


def _route_stdlib_logging(
    level: int, filters: list[Any], common: list[Any], stream: TextIO | None
) -> None:
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[structlog.contextvars.merge_contextvars, _add_logger_name],
        processors=[*filters, _strip_meta, *common],
    )
    handler = _StdoutHandler(stream)
    handler.setFormatter(formatter)
    handler.addFilter(_not_an_access_line)
    setattr(handler, _HANDLER_MARK, True)
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    for name in UVICORN_LOGGERS:  # uvicorn installs its own plain-text handlers at startup
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
        uvicorn_logger.setLevel(logging.NOTSET)
    for name in DROPPED_STDLIB_LOGGERS:  # no record reaches any handler (caplog, Sentry...)
        logging.getLogger(name).disabled = True


def _strip_meta(_logger: Any, _method: str, event: MutableMapping[str, Any]) -> Mapping[str, Any]:
    """`remove_processors_meta`, plus a raw traceback tuple in dev (LOG_PROMPTS) mode."""
    cleaned = {k: v for k, v in event.items() if k not in ("_record", "_from_structlog")}
    if "exc_info" in cleaned:
        cleaned["error_class"] = cleaned.get("error_class") or _error_class(cleaned["exc_info"])
        del cleaned["exc_info"]
    return cleaned
