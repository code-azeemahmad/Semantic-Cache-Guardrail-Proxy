"""Pure freshness rules for cached auth entries and the directory backoff (OD-11, ADR-017)."""

import pytest

from gateway.auth.freshness import (
    AUTH_CACHE_FRESH_S,
    DIRECTORY_RETRY_S,
    DirectoryBackoff,
    age_s,
    is_fresh,
)

T0 = 1_765_000_000_000


@pytest.mark.parametrize(
    ("age_ms", "fresh"),
    [
        (0, True),
        (AUTH_CACHE_FRESH_S * 1000 - 1, True),
        (AUTH_CACHE_FRESH_S * 1000, False),
        (3_600_000, False),
        (-1, False),  # stamped in the future: the clock moved back, re-read
    ],
)
def test_is_fresh_for_300_seconds_from_the_read(age_ms: int, fresh: bool) -> None:
    assert is_fresh(T0, T0 + age_ms) is fresh


def test_age_is_whole_seconds_and_never_negative() -> None:
    assert age_s(T0, T0 + 61_999) == 61
    assert age_s(T0, T0 - 5_000) == 0


def test_backoff_holds_for_the_retry_period_after_a_failure() -> None:
    backoff = DirectoryBackoff()
    assert backoff.ready(T0)

    backoff.failed(T0)

    assert not backoff.ready(T0 + DIRECTORY_RETRY_S * 1000 - 1)
    assert backoff.ready(T0 + DIRECTORY_RETRY_S * 1000)


def test_a_success_clears_the_backoff() -> None:
    backoff = DirectoryBackoff()
    backoff.failed(T0)

    backoff.succeeded()

    assert backoff.ready(T0)
