"""Token bucket wrapper: script arguments and reply parsing (pure parts; the Lua script
itself runs against real Redis in tests/integration/test_token_bucket.py)."""

import pytest

from gateway.ratelimit.limiter import (
    BUDGET_TTL_S,
    REQUEST_COST,
    Decision,
    script_args,
)
from tests.fakes.auth import DEFAULT_POLICY

NOW_MS = 1_765_000_000_000


def test_script_args_follow_the_policy() -> None:
    policy = DEFAULT_POLICY.model_copy(update={"rpm": 120, "burst": 20})

    args = script_args(policy, now_ms=NOW_MS, reserve=750, budget_retry_ms=1234)

    assert args == [20, repr(120 / 60_000), NOW_MS, REQUEST_COST, 200_000, 750, BUDGET_TTL_S, 1234]


def test_budget_counter_lives_48_hours() -> None:
    assert BUDGET_TTL_S == 48 * 3600


@pytest.mark.parametrize("reserve", [-1, 1.5])
def test_reserve_must_be_a_non_negative_integer(reserve: float) -> None:
    with pytest.raises(ValueError, match="reserve"):
        script_args(DEFAULT_POLICY, now_ms=NOW_MS, reserve=reserve, budget_retry_ms=0)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ([1, 9, 0, 0], Decision(allowed=True, remaining=9, retry_after_ms=0, reason="ok")),
        ([0, 0, 1500, 1], Decision(allowed=False, remaining=0, retry_after_ms=1500, reason="rate")),
        (
            [0, 4, 60_000, 2],
            Decision(allowed=False, remaining=4, retry_after_ms=60_000, reason="budget"),
        ),
    ],
)
def test_reply_parsing(reply: list[int], expected: Decision) -> None:
    assert Decision.from_reply(reply) == expected


@pytest.mark.parametrize("reply", [[1, 2, 3], [1, 2, 3, 9], "nope", None, [1, "x", 0, 0]])
def test_unexpected_reply_is_rejected(reply: object) -> None:
    with pytest.raises(ValueError, match="unexpected limiter reply"):
        Decision.from_reply(reply)


@pytest.mark.parametrize(("ms", "seconds"), [(0, 1), (1, 1), (1000, 1), (1001, 2), (59_500, 60)])
def test_retry_after_rounds_up_to_whole_seconds_and_at_least_one(ms: int, seconds: int) -> None:
    assert (
        Decision(allowed=False, remaining=0, retry_after_ms=ms, reason="rate").retry_after_s
        == seconds
    )
