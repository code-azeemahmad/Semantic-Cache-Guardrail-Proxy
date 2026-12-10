"""Token estimation and reconciliation maths (pure; docs/design.md section 8)."""

import datetime
import uuid

import pytest

from gateway.api.schemas import MAX_COMPLETION_TOKENS, ChatCompletionRequest
from gateway.providers.base import Usage
from gateway.ratelimit.tokens import (
    CHARS_PER_TOKEN,
    Reservation,
    actual_tokens,
    estimate_prompt_tokens,
    estimate_text_tokens,
    reconcile_delta,
    reserve_for,
)

TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
DAY = datetime.date(2026, 12, 10)


def request(*contents: str, max_tokens: int | None = None) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model="m",
        messages=[{"role": "user", "content": c} for c in contents],  # type: ignore[misc]
        max_tokens=max_tokens,
    )


@pytest.mark.parametrize(("text", "tokens"), [("", 0), ("a", 1), ("abcd", 1), ("abcde", 2)])
def test_text_estimate_is_chars_over_four_rounded_up(text: str, tokens: int) -> None:
    assert CHARS_PER_TOKEN == 4
    assert estimate_text_tokens(text) == tokens


def test_prompt_estimate_counts_every_message() -> None:
    assert estimate_prompt_tokens(request("a" * 10, "b" * 6)) == 4  # 16 chars


def test_prompt_estimate_counts_characters_not_bytes() -> None:
    assert estimate_prompt_tokens(request("é" * 8)) == 2


def test_reserve_is_prompt_estimate_plus_max_tokens() -> None:
    assert reserve_for(request("a" * 400, max_tokens=50)) == 150


def test_reserve_without_max_tokens_assumes_the_cap() -> None:
    assert reserve_for(request("a" * 400)) == 100 + MAX_COMPLETION_TOKENS


def test_actual_tokens_prefer_reported_usage() -> None:
    usage = Usage(prompt_tokens=30, completion_tokens=12)
    assert actual_tokens(usage, prompt_estimate=999, completion_chars=999) == 42


def test_actual_tokens_without_usage_are_estimated_from_what_was_produced() -> None:
    """Interrupted streams and failed calls report no usage."""
    assert actual_tokens(None, prompt_estimate=100, completion_chars=41) == 111


def test_nothing_produced_costs_nothing() -> None:
    """Upstream failed before any output: the reservation is refunded in full."""
    assert actual_tokens(None, prompt_estimate=100, completion_chars=0, produced=False) == 0


def test_reconcile_delta_returns_the_difference() -> None:
    reservation = Reservation(tenant_id=TENANT, day=DAY, tokens=500)
    assert reconcile_delta(reservation, 120) == -380
    assert reconcile_delta(reservation, 600) == 100  # usage above the estimate is charged


def test_reservation_rejects_negative_tokens() -> None:
    with pytest.raises(ValueError, match="tokens"):
        Reservation(tenant_id=TENANT, day=DAY, tokens=-1)


def test_actual_tokens_rejects_negative_usage() -> None:
    with pytest.raises(ValueError, match="usage"):
        actual_tokens(Usage(prompt_tokens=-5, completion_tokens=1), 0, 0)
