"""Pure freshness rules for cached auth entries and the directory backoff (OD-11, ADR-017)."""

import pytest

from gateway.api import admin
from gateway.auth import lookup, read_through
from gateway.auth.freshness import (
    AUTH_CACHE_FRESH_S,
    DIRECTORY_RETRY_S,
    DirectoryBackoff,
    age_s,
    is_fresh,
)
from gateway.auth.read_through import StampClock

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
    now = [T0]
    backoff = DirectoryBackoff(lambda: now[0])
    assert backoff.ready()

    backoff.failed()

    now[0] = T0 + DIRECTORY_RETRY_S * 1000 - 1
    assert not backoff.ready()
    now[0] = T0 + DIRECTORY_RETRY_S * 1000
    assert backoff.ready()


def test_a_success_clears_the_backoff() -> None:
    backoff = DirectoryBackoff(lambda: T0)
    backoff.failed()

    backoff.succeeded()

    assert backoff.ready()


def test_stamps_never_go_backwards_when_the_wall_clock_does() -> None:
    wall = [T0]
    clock = StampClock(lambda: wall[0])
    first = clock()

    wall[0] = T0 - 500  # NTP steps back half a second
    after_step = [clock(), clock()]
    wall[0] = T0 + 10
    caught_up = clock()

    assert first == T0
    assert after_step == [T0 + 1, T0 + 2]
    assert caught_up == T0 + 10


def test_the_request_path_and_admin_share_one_stamp_clock() -> None:
    assert admin.wall_clock_ms is lookup.wall_clock_ms is read_through.wall_clock_ms
    assert isinstance(read_through.wall_clock_ms, StampClock)
