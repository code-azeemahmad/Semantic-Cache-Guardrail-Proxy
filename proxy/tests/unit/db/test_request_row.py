"""Request-log row assembly (T7.2, docs/database.md `requests`): pure, no I/O."""

import uuid
from datetime import UTC, datetime

import pytest

from gateway.db.models import OUTCOMES
from gateway.db.request_row import (
    UNKNOWN_MODEL,
    RequestFacts,
    RequestRow,
    build_row,
    outcome_for,
)

TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
KEY = uuid.UUID("00000000-0000-4000-8000-0000000000bb")
REQUEST = uuid.UUID("00000000-0000-4000-8000-0000000000cc")
NOW = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("status", "code", "outcome"),
    [
        (200, None, "ok"),
        (None, None, "client_cancelled"),
        (499, None, "client_cancelled"),
        (429, "rate_limited", "rate_limited"),
        (429, "budget_exceeded", "rate_limited"),
        (403, "blocked_by_guardrail", "blocked"),
        (400, "prompt_too_long", "blocked"),
        (502, "output_blocked", "blocked"),
        (503, "overloaded", "overloaded"),
        (503, "guardrail_unavailable", "overloaded"),
        (503, "upstream_unavailable", "upstream_error"),
        (502, "upstream_error", "upstream_error"),
        (504, "upstream_timeout", "upstream_error"),
        (400, "invalid_request", "invalid_request"),
        (400, "model_not_allowed", "invalid_request"),
        (500, "internal_error", "error"),
        (500, None, "error"),
    ],
)
def test_outcome_for(status: int | None, code: str | None, outcome: str) -> None:
    assert outcome_for(status, code) == outcome
    assert outcome in OUTCOMES


def test_prompt_too_long_code_is_the_one_the_error_uses() -> None:
    from gateway.api.errors import PromptTooLongError

    assert outcome_for(400, PromptTooLongError.code) == "blocked"


def full_facts() -> RequestFacts:
    facts = RequestFacts()
    facts.model_requested = "default"
    facts.model_used = "primary-x"
    facts.cache_status = "miss"
    facts.stream = True
    facts.ttft_ms = 120
    facts.queue_wait_ms = 3
    facts.tokens_in = 9
    facts.tokens_out = 2
    facts.guardrail_flags = {"pii": "redact"}
    return facts


def build(facts: RequestFacts, status: int | None = 200) -> RequestRow:
    return build_row(
        facts,
        request_id=REQUEST,
        client_request_id=None,
        tenant_id=TENANT,
        api_key_id=KEY,
        created_at=NOW,
        status=status,
        latency_s=0.2504,
    )


def test_build_row_copies_the_facts() -> None:
    row = build(full_facts())
    assert row == RequestRow(
        request_id=REQUEST,
        client_request_id=None,
        tenant_id=TENANT,
        api_key_id=KEY,
        created_at=NOW,
        model_requested="default",
        model_used="primary-x",
        cache_status="miss",
        similarity=None,
        status_code=200,
        outcome="ok",
        stream=True,
        latency_ms=250,
        ttft_ms=120,
        queue_wait_ms=3,
        tokens_in=9,
        tokens_out=2,
        guardrail_flags={"pii": "redact"},
        error_code=None,
    )


def test_empty_facts_give_safe_defaults() -> None:
    row = build(RequestFacts(), status=None)
    assert row.model_requested == UNKNOWN_MODEL
    assert row.cache_status is None
    assert (row.status_code, row.outcome) == (499, "client_cancelled")
    assert (row.queue_wait_ms, row.tokens_in, row.tokens_out) == (0, 0, 0)
    assert row.guardrail_flags == {}
    assert row.stream is False


def test_row_flags_are_a_copy() -> None:
    facts = full_facts()
    row = build(facts)
    facts.guardrail_flags["injection"] = "flag"
    assert row.guardrail_flags == {"pii": "redact"}


def test_hit_rows_have_no_model_used() -> None:
    facts = full_facts()
    facts.cache_status = "hit_l2"
    facts.similarity = 0.93
    row = build(facts)
    assert row.model_used is None
    assert row.similarity == 0.93


def test_unknown_cache_status_is_dropped() -> None:
    facts = full_facts()
    facts.cache_status = "weird"
    assert build(facts).cache_status is None


def test_as_insert_has_every_column_except_id() -> None:
    from gateway.db.models import RequestLog

    columns = {c.name for c in RequestLog.__table__.columns} - {"id"}
    assert set(build(full_facts()).as_insert()) == columns


def test_counts_are_clamped_to_the_int_columns() -> None:
    facts = full_facts()
    facts.tokens_in = 2**40  # absurd upstream usage must not poison a whole batch
    facts.tokens_out = -3
    facts.ttft_ms = 2**35
    row = build(facts)
    assert (row.tokens_in, row.tokens_out, row.ttft_ms) == (2**31 - 1, 0, 2**31 - 1)


def test_text_columns_only_take_label_shaped_values() -> None:
    facts = full_facts()
    facts.model_used = "Tell me about jane.doe@example.com"
    facts.error_code = "a sentence with spaces"
    facts.guardrail_flags = {"pii": "redact", "jane doe": "flag"}
    row = build(facts)
    assert row.model_used == "other"
    assert row.error_code == "other"
    assert row.guardrail_flags == {"pii": "redact", "other": "flag"}
    assert build(full_facts()).model_used == "primary-x"


def test_config_style_model_names_are_kept() -> None:
    facts = full_facts()
    facts.model_used = "gemma2:2b"
    facts.model_requested = "qwen2.5:0.5b"
    row = build(facts)
    assert (row.model_used, row.model_requested) == ("gemma2:2b", "qwen2.5:0.5b")
