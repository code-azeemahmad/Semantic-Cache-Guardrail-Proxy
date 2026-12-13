import asyncio
import gc
import io
import json
import logging
import uuid
from typing import Any

import pytest
import structlog
from pydantic import ValidationError

from gateway.config import Settings
from gateway.logs import SAFE_FIELDS, configure_logging, sanitize

PII = "jane@example.com"


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def records(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def emit(stream: io.StringIO, level: str = "info", **fields: Any) -> list[dict[str, Any]]:
    getattr(structlog.get_logger("test"), level)("something_happened", **fields)
    return records(stream)


def configured(**overrides: Any) -> io.StringIO:
    stream = io.StringIO()
    configure_logging(settings(**overrides), stream=stream)
    return stream


# ---------- shape ----------


def test_logs_are_json_with_level_timestamp_and_event() -> None:
    stream = configured()

    [record] = emit(stream, status=200)

    assert record["event"] == "something_happened"
    assert record["level"] == "info"
    assert record["status"] == 200
    assert record["timestamp"].endswith("Z")


def test_bound_request_id_appears_in_every_record() -> None:
    stream = configured()

    with structlog.contextvars.bound_contextvars(request_id="req-1"):
        [record] = emit(stream)

    assert record["request_id"] == "req-1"


def test_level_filter_drops_lower_levels() -> None:
    stream = configured(log_level="WARNING")

    assert emit(stream, "info") == []
    assert len(emit(stream, "warning")) == 1


def test_log_level_is_case_insensitive_and_validated() -> None:
    assert settings(log_level="debug").log_level == "DEBUG"
    with pytest.raises(ValidationError):
        settings(log_level="LOUD")


# ---------- field allowlist ----------


@pytest.mark.parametrize(
    "field",
    [
        "prompt",
        "Prompt",
        "messages",
        "content",
        "text",
        "input",
        "query",
        "body",
        "delta",
        "choices",
        "prompt_norm",
        "answer",
        "authorization",
        "api_key",
        "key",
        "headers",
        "token",
    ],
)
def test_fields_outside_the_allowlist_are_dropped_by_name(field: str) -> None:
    stream = configured()

    [record] = emit(stream, **{field: PII})

    assert field not in record and PII not in stream.getvalue()
    assert record["dropped_fields"] == [field]


def test_nested_values_under_allowed_names_cannot_smuggle_text() -> None:
    stream = configured()

    [record] = emit(stream, model={"messages": [{"content": PII}]}, status=[PII])

    assert PII not in stream.getvalue()
    assert record["dropped_fields"] == ["model", "status"]


def test_allowed_scalar_fields_pass_through() -> None:
    stream = configured()

    [record] = emit(stream, status=503, error_class="X", similarity=0.93, response_started=True)

    assert {k: record[k] for k in ("status", "error_class", "similarity", "response_started")} == {
        "status": 503,
        "error_class": "X",
        "similarity": 0.93,
        "response_started": True,
    }
    assert "dropped_fields" not in record


def test_everything_is_kept_when_prompt_logging_is_on_in_dev() -> None:
    stream = configured(env="dev", log_prompts=True)

    [record] = emit(stream, prompt="hello", nested={"a": 1})

    assert record["prompt"] == "hello" and record["nested"] == {"a": 1}


def test_sanitize_does_not_mutate_its_input() -> None:
    event = {"event": "x", "prompt": "p", "status": 200}

    sanitize(None, "info", event)

    assert event == {"event": "x", "prompt": "p", "status": 200}


def test_safe_fields_include_the_ones_the_code_uses() -> None:
    assert {"request_id", "tenant_id", "error_class", "status", "response_started"} <= SAFE_FIELDS


def test_cache_flush_log_keeps_the_new_namespace() -> None:
    event = {"event": "admin_cache_flushed", "tenant_id": str(uuid.uuid4()), "cache_ns": 2}

    assert sanitize(None, "info", event) == event


@pytest.mark.parametrize("event_name", ["key_served_stale", "tenant_served_stale"])
def test_served_stale_log_keeps_the_entry_age(event_name: str) -> None:
    event = {"event": event_name, "age_s": 3000}

    assert sanitize(None, "warning", event) == event


@pytest.mark.parametrize("reason", ["queue_full", "queue_full_early", "queue_timeout"])
def test_admission_rejected_log_keeps_the_reason(reason: str) -> None:
    # fixed labels from AdmissionLimiter; found dropped in the ADR-018 overload run
    event = {"event": "admission_rejected", "admission_reason": reason}

    assert sanitize(None, "info", event) == event


def test_a_free_text_admission_reason_is_redacted() -> None:
    event = {"event": "admission_rejected", "admission_reason": "she asked about her diagnosis"}

    assert sanitize(None, "info", event)["admission_reason"] == "<redacted>"


def test_a_generic_reason_key_is_still_dropped() -> None:
    # a common kwarg name: an allowlisted `reason` would let a digest, IP or model name through
    # under any future log call (ADR-018 privacy review), so the field name is specific
    event = {"event": "x", "reason": "a" * 64}

    assert sanitize(None, "info", event) == {"event": "x", "dropped_fields": ["reason"]}


def test_fallback_log_keeps_both_model_names() -> None:
    # config values only (PRIMARY_MODEL / FALLBACK_MODEL); found dropped in the T6.7 exit run
    event = {
        "event": "route_fallback",
        "failed_model": "gemma2:2b",
        "fallback_model": "qwen2.5:0.5b",
    }

    assert sanitize(None, "warning", event) == event


# ---------- exceptions ----------


@pytest.mark.parametrize("kwargs", [{"exc_info": "error"}, {"error": "error"}])
def test_exceptions_are_reduced_to_their_class_name(kwargs: dict[str, str]) -> None:
    stream = configured()
    error = ValueError(f"bad {PII}")

    [record] = emit(stream, "error", **{k: error for k in kwargs})

    assert PII not in stream.getvalue()
    assert record["error_class"] == "ValueError"


def test_log_exception_inside_except_keeps_only_the_class() -> None:
    stream = configured()
    try:
        raise KeyError(PII)
    except KeyError:
        structlog.get_logger("test").exception("lookup_failed")

    [record] = records(stream)
    assert record["error_class"] == "KeyError" and PII not in stream.getvalue()


# ---------- event names ----------


def test_event_text_from_fstrings_or_percent_args_is_replaced() -> None:
    stream = configured()
    log = structlog.get_logger("test")

    log.info(f"user said {PII}")
    log.info("user said %s", PII)

    assert [r["event"] for r in records(stream)] == ["invalid_event", "invalid_event"]
    assert PII not in stream.getvalue()


# ---------- stdlib logging ----------


def test_stdlib_records_go_through_the_same_filters() -> None:
    stream = configured()

    logging.getLogger("httpx").warning("stdlib %s", PII)

    [record] = records(stream)
    assert record["event"] == "stdlib_log" and record["logger"] == "httpx"
    assert record["level"] == "warning" and PII not in stream.getvalue()


def test_trusted_server_lifecycle_messages_are_kept() -> None:
    stream = configured()

    logging.getLogger("uvicorn.error").info(
        "Uvicorn running on %s://%s:%d (Press CTRL+C to quit)", "http", "127.0.0.1", 8000
    )

    [record] = records(stream)
    assert record["event"] == "Uvicorn running on http://127.0.0.1:8000 (Press CTRL+C to quit)"


def test_uvicorn_access_lines_are_never_written() -> None:
    stream = configured()

    logging.getLogger("uvicorn.access").info('%s - "%s %s"', "10.0.0.1:5", "GET", f"/x?key={PII}")

    assert stream.getvalue() == ""


@pytest.mark.parametrize("name", ["presidio-analyzer", "presidio-anonymizer", "decision_process"])
def test_text_bearing_library_loggers_create_no_records(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    stream = configured(log_level="DEBUG")

    with caplog.at_level(logging.DEBUG):
        logging.getLogger(name).error("Failed to validate text %s", PII)

    assert stream.getvalue() == ""
    assert caplog.records == []


def test_text_bearing_library_loggers_are_kept_with_log_prompts() -> None:
    stream = configured(log_prompts=True)

    logging.getLogger("presidio-analyzer").warning("dev %s", PII)

    assert PII in stream.getvalue()
    configured()  # back to the filtered default for later tests
    assert logging.getLogger("presidio-analyzer").disabled


def test_stdlib_level_follows_log_level() -> None:
    stream = configured(log_level="ERROR")

    logging.getLogger("httpx").warning("noise")

    assert stream.getvalue() == ""


def test_unretrieved_task_exception_is_logged_by_class_only() -> None:
    stream = configured()

    async def fail() -> None:
        raise ValueError(PII)

    async def main() -> None:
        task = asyncio.get_running_loop().create_task(fail())
        await asyncio.sleep(0)
        del task

    asyncio.run(main())
    gc.collect()

    [record] = [r for r in records(stream) if r.get("logger") == "asyncio"]
    assert record["error_class"] == "ValueError" and PII not in stream.getvalue()


def test_reconfiguring_does_not_stack_root_handlers() -> None:
    configured()
    stream = configured()

    logging.getLogger("httpx").warning("once")

    assert len(records(stream)) == 1


def test_stdlib_traceback_is_reduced_to_its_class_even_in_dev() -> None:
    stream = configured(env="dev", log_prompts=True)
    try:
        raise ValueError(PII)
    except ValueError:
        logging.getLogger("httpx").exception("request failed")

    [record] = records(stream)
    assert record["error_class"] == "ValueError" and "exc_info" not in record


# ---------- audit follow-ups ----------


def test_uvicorn_websocket_lines_with_client_address_and_query_are_not_kept() -> None:
    stream = configured()

    logging.getLogger("uvicorn.error").info(
        '%s - "WebSocket %s" 403', "10.0.0.1:5", f"/v1/x?email={PII}"
    )

    [record] = records(stream)
    assert record["event"] == "stdlib_log" and record["logger"] == "uvicorn.error"
    assert PII not in stream.getvalue() and "10.0.0.1" not in stream.getvalue()


def test_lifespan_failure_traceback_text_is_not_kept() -> None:
    stream = configured()

    logging.getLogger("uvicorn.error").error(f"Traceback ... postgresql://u:secret@db/{PII}")

    assert records(stream)[0]["event"] == "stdlib_log"
    assert "secret" not in stream.getvalue() and PII not in stream.getvalue()


def test_free_text_under_an_allowed_key_is_redacted() -> None:
    stream = configured()

    [record] = emit(stream, model=f"tell me about {PII}", path="/v1/chat/completions")

    assert record["model"] == "<redacted>" and record["dropped_fields"] == ["model"]
    assert record["path"] == "/v1/chat/completions" and PII not in stream.getvalue()


def test_uvicorn_access_logger_is_disabled_for_every_handler() -> None:
    configured()

    assert logging.getLogger("uvicorn.access").disabled is True


def test_structlog_and_stdlib_follow_the_current_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(settings())

    structlog.get_logger("test").info("from_structlog")
    logging.getLogger("httpx").warning("from stdlib")

    out = capsys.readouterr().out
    assert "from_structlog" in out and "stdlib_log" in out


def test_api_key_shaped_values_are_redacted_even_under_allowed_keys() -> None:
    stream = configured()
    key = "sk-" + "A1b2C3d4E5" * 4 + "xyz"

    [record] = emit(stream, key_id=key, model="sk-abcde")

    assert record["key_id"] == "<redacted>" and record["model"] == "<redacted>"
    assert "sk-" not in stream.getvalue()
