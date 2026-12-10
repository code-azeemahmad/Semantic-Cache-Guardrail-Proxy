import io
import json
from typing import Any

import pytest
import structlog
from pydantic import ValidationError

from gateway.config import Settings
from gateway.logs import TEXT_FIELDS, configure_logging, drop_text_fields


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def emit(stream: io.StringIO, level: str = "info", **fields: Any) -> list[dict[str, Any]]:
    getattr(structlog.get_logger("test"), level)("something_happened", **fields)
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_logs_are_json_with_level_timestamp_and_event() -> None:
    stream = io.StringIO()
    configure_logging(settings(), stream=stream)

    [record] = emit(stream, status=200)

    assert record["event"] == "something_happened"
    assert record["level"] == "info"
    assert record["status"] == 200
    assert record["timestamp"].endswith("Z")


def test_bound_request_id_appears_in_every_record() -> None:
    stream = io.StringIO()
    configure_logging(settings(), stream=stream)

    with structlog.contextvars.bound_contextvars(request_id="req-1"):
        [record] = emit(stream)

    assert record["request_id"] == "req-1"


def test_level_filter_drops_lower_levels() -> None:
    stream = io.StringIO()
    configure_logging(settings(log_level="WARNING"), stream=stream)

    assert emit(stream, "info") == []
    assert len(emit(stream, "warning")) == 1


@pytest.mark.parametrize("field", sorted(TEXT_FIELDS))
def test_text_fields_are_dropped_unless_prompt_logging_is_on(field: str) -> None:
    stream = io.StringIO()
    configure_logging(settings(log_prompts=False), stream=stream)

    [record] = emit(stream, **{field: "jane@example.com"})

    assert field not in record
    assert "jane@example.com" not in stream.getvalue()


def test_text_fields_are_kept_when_prompt_logging_is_on_in_dev() -> None:
    stream = io.StringIO()
    configure_logging(settings(env="dev", log_prompts=True), stream=stream)

    [record] = emit(stream, prompt="hello")

    assert record["prompt"] == "hello"


def test_drop_text_fields_leaves_other_keys_alone() -> None:
    event = {"event": "x", "prompt": "p", "status": 200}

    assert drop_text_fields(event) == {"event": "x", "status": 200}
    assert event == {"event": "x", "prompt": "p", "status": 200}  # not mutated


def test_log_level_is_case_insensitive_and_validated() -> None:
    assert settings(log_level="debug").log_level == "DEBUG"
    with pytest.raises(ValidationError):
        settings(log_level="LOUD")
