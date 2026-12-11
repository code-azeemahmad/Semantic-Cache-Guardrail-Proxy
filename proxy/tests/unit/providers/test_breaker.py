"""T6.1: the circuit-breaker state machine (`providers/breaker.py`, pure).

Time is a plain float passed in; nothing sleeps. See docs/design.md section 6.
"""

import ast
import random
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from gateway.providers import breaker as breaker_module
from gateway.providers.breaker import (
    Breaker,
    BreakerConfig,
    BreakerState,
    Outcome,
    Permit,
    admit,
    closed_breaker,
    observed_state,
    record,
)

CFG = BreakerConfig()
S, F, T, IGN = Outcome.SUCCESS, Outcome.FAILURE, Outcome.TIMEOUT, Outcome.IGNORED


def feed(b: Breaker, outcomes: list[Outcome], now: float = 0.0) -> Breaker:
    """Admit and record each outcome in turn while the breaker lets calls through."""
    for outcome in outcomes:
        b, adm = admit(b, CFG, now)
        assert adm.allowed, "breaker rejected a call the test expected to pass"
        assert adm.permit is not None
        b = record(b, CFG, adm.permit, outcome, now)
    return b


def open_breaker(now: float = 0.0) -> Breaker:
    b = feed(closed_breaker(CFG), [T, T, T], now)
    assert b.state is BreakerState.OPEN
    return b


def half_open_probe(b: Breaker, now: float) -> tuple[Breaker, Permit]:
    b, adm = admit(b, CFG, now)
    assert adm.allowed and adm.permit is not None and adm.permit.probe
    assert adm.state is BreakerState.HALF_OPEN
    return b, adm.permit


class TestClosed:
    def test_stays_closed_below_min_calls_even_when_all_fail(self) -> None:
        b = feed(closed_breaker(CFG), [F] * 9)
        assert b.state is BreakerState.CLOSED

    def test_opens_at_min_calls_with_half_failing(self) -> None:
        b = feed(closed_breaker(CFG), [S] * 5 + [F] * 5)
        assert b.state is BreakerState.OPEN

    def test_stays_closed_below_failure_ratio(self) -> None:
        b = feed(closed_breaker(CFG), [S] * 6 + [F] * 4)
        assert b.state is BreakerState.CLOSED

    def test_window_rolls_so_old_failures_drop_out(self) -> None:
        b = feed(closed_breaker(CFG), [S] * 10 + [F] * 4 + [S] * 6)
        assert b.state is BreakerState.CLOSED
        assert len(b.window) == CFG.window_size
        b = feed(b, [F] * 4)  # 8 failures of 20 is still under 50%
        assert b.state is BreakerState.CLOSED

    def test_ratio_uses_only_the_last_window(self) -> None:
        # 10 early failures would be 100% of an unbounded history.
        b = closed_breaker(CFG)
        b = replace(b, window=(True,) * 10 + (False,) * 10)
        b = feed(b, [S] * 10)  # the failures roll out entirely
        assert b.state is BreakerState.CLOSED
        assert sum(b.window) == 0

    def test_three_consecutive_timeouts_open_with_few_calls(self) -> None:
        b = feed(closed_breaker(CFG), [T, T, T])
        assert b.state is BreakerState.OPEN

    @pytest.mark.parametrize("breaker_outcome", [S, F, IGN])
    def test_a_non_timeout_between_resets_the_streak(self, breaker_outcome: Outcome) -> None:
        b = feed(closed_breaker(CFG), [T, breaker_outcome, T, T])
        if breaker_outcome is IGN:  # ignored touches neither window nor streak
            assert b.state is BreakerState.OPEN
        else:
            assert b.state is BreakerState.CLOSED

    def test_ignored_changes_nothing(self) -> None:
        before = feed(closed_breaker(CFG), [S, F])
        after = feed(before, [IGN] * 50)
        assert after.window == before.window
        assert after.timeout_streak == before.timeout_streak
        assert after.state is BreakerState.CLOSED

    def test_opening_clears_window_and_streak_and_sets_base_cooldown(self) -> None:
        b = open_breaker(now=5.0)
        assert b.window == ()
        assert b.timeout_streak == 0
        assert b.cooldown_s == CFG.base_cooldown_s
        assert b.opened_at == 5.0

    def test_every_state_change_bumps_the_epoch(self) -> None:
        b = closed_breaker(CFG)
        assert open_breaker().epoch == b.epoch + 1


class TestOpen:
    def test_rejects_with_remaining_cooldown(self) -> None:
        b = open_breaker(now=100.0)
        _, adm = admit(b, CFG, 110.0)
        assert not adm.allowed
        assert adm.state is BreakerState.OPEN
        assert adm.permit is None
        assert adm.retry_after_s == pytest.approx(20.0)

    def test_retry_after_never_below_one_second(self) -> None:
        b = open_breaker(now=0.0)
        _, adm = admit(b, CFG, 29.9999)
        assert not adm.allowed
        assert adm.retry_after_s == 1.0

    def test_still_open_just_before_the_cooldown_ends(self) -> None:
        b = open_breaker(now=0.0)
        _, adm = admit(b, CFG, 30.0 - 1e-6)
        assert not adm.allowed

    def test_first_admit_at_cooldown_is_a_half_open_probe(self) -> None:
        b = open_breaker(now=0.0)
        b2, adm = admit(b, CFG, 30.0)
        assert adm.allowed
        assert adm.state is BreakerState.HALF_OPEN
        assert adm.permit is not None and adm.permit.probe
        assert b2.state is BreakerState.HALF_OPEN
        assert b2.epoch == b.epoch + 1

    def test_rejecting_does_not_change_the_snapshot(self) -> None:
        b = open_breaker(now=0.0)
        b2, _ = admit(b, CFG, 5.0)
        assert b2 == b

    def test_late_report_from_before_opening_is_ignored(self) -> None:
        b, adm = admit(closed_breaker(CFG), CFG, 0.0)
        assert adm.permit is not None
        b = feed(b, [T, T, T])  # opens while the first call is still in flight
        b2 = record(b, CFG, adm.permit, S, 1.0)
        assert b2 == b


class TestHalfOpen:
    def test_second_admit_while_probe_in_flight_is_rejected(self) -> None:
        b, _ = half_open_probe(open_breaker(), 30.0)
        b2, adm = admit(b, CFG, 31.0)
        assert not adm.allowed
        assert adm.state is BreakerState.HALF_OPEN
        assert adm.retry_after_s == 5.0  # capped: the probe usually ends well before its lease
        assert b2 == b

    def test_two_probe_successes_close_and_reset_cooldown(self) -> None:
        b, p1 = half_open_probe(open_breaker(), 30.0)
        b = record(b, CFG, p1, S, 31.0)
        assert b.state is BreakerState.HALF_OPEN
        assert b.probe_started_at is None  # slot is free for the next probe
        b, p2 = half_open_probe(b, 32.0)
        b = record(b, CFG, p2, S, 33.0)
        assert b.state is BreakerState.CLOSED
        assert b.window == ()
        assert b.timeout_streak == 0
        assert b.cooldown_s == CFG.base_cooldown_s

    def test_probe_failure_reopens_with_doubled_cooldown(self) -> None:
        b, p = half_open_probe(open_breaker(now=0.0), 30.0)
        b = record(b, CFG, p, F, 31.0)
        assert b.state is BreakerState.OPEN
        assert b.cooldown_s == 60.0
        assert b.opened_at == 31.0
        _, adm = admit(b, CFG, 90.9)
        assert not adm.allowed
        _, adm = admit(b, CFG, 91.0)
        assert adm.allowed

    def test_probe_timeout_counts_as_failure(self) -> None:
        b, p = half_open_probe(open_breaker(), 30.0)
        b = record(b, CFG, p, T, 31.0)
        assert b.state is BreakerState.OPEN
        assert b.cooldown_s == 60.0

    def test_cooldown_doubles_up_to_the_cap(self) -> None:
        b = open_breaker(now=0.0)
        now = 0.0
        seen = []
        for _ in range(6):
            now += b.cooldown_s
            b, p = half_open_probe(b, now)
            b = record(b, CFG, p, F, now)
            seen.append(b.cooldown_s)
        assert seen == [60.0, 120.0, 240.0, 300.0, 300.0, 300.0]

    def test_a_success_between_failures_does_not_reset_the_cooldown(self) -> None:
        b, p = half_open_probe(open_breaker(), 30.0)
        b = record(b, CFG, p, F, 30.0)  # cooldown 60
        b, p = half_open_probe(b, 90.0)
        b = record(b, CFG, p, S, 90.0)  # one success only
        b, p = half_open_probe(b, 91.0)
        b = record(b, CFG, p, F, 91.0)
        assert b.cooldown_s == 120.0

    def test_ignored_probe_frees_the_slot_and_counts_nothing(self) -> None:
        b, p = half_open_probe(open_breaker(), 30.0)
        b = record(b, CFG, p, S, 31.0)
        b, p = half_open_probe(b, 32.0)
        b = record(b, CFG, p, IGN, 33.0)
        assert b.state is BreakerState.HALF_OPEN
        assert b.probe_started_at is None
        assert b.probe_successes == 1

    def test_probe_lease_expires_and_a_new_probe_is_admitted(self) -> None:
        b, _ = half_open_probe(open_breaker(), 30.0)
        _, adm = admit(b, CFG, 30.0 + CFG.probe_lease_s - 0.001)
        assert not adm.allowed
        b2, adm = admit(b, CFG, 30.0 + CFG.probe_lease_s)
        assert adm.allowed and adm.permit is not None and adm.permit.probe
        assert adm.permit.epoch == b2.epoch

    def test_recording_the_same_probe_twice_counts_once(self) -> None:
        b, p = half_open_probe(open_breaker(), 30.0)
        b = record(b, CFG, p, S, 31.0)
        assert record(b, CFG, p, S, 31.0) == b
        assert b.state is BreakerState.HALF_OPEN

    def test_lease_outlasts_the_total_timeout(self) -> None:
        assert CFG.probe_lease_s > 120.0

    def test_stale_probe_report_after_lease_expiry_is_ignored(self) -> None:
        b, old = half_open_probe(open_breaker(), 30.0)
        b, new = half_open_probe(b, 30.0 + CFG.probe_lease_s)
        assert old.epoch != new.epoch
        assert record(b, CFG, old, F, 200.0) == b

    def test_non_probe_permit_in_half_open_is_ignored(self) -> None:
        b, _ = half_open_probe(open_breaker(), 30.0)
        stray = Permit(epoch=b.epoch, probe=False)
        assert record(b, CFG, stray, F, 31.0) == b

    def test_reopening_after_close_starts_from_the_base_cooldown(self) -> None:
        b, p = half_open_probe(open_breaker(), 30.0)
        b = record(b, CFG, p, F, 30.0)  # 60 s
        b, p = half_open_probe(b, 90.0)
        b = record(b, CFG, p, S, 90.0)
        b, p = half_open_probe(b, 91.0)
        b = record(b, CFG, p, S, 91.0)
        assert b.state is BreakerState.CLOSED
        b = feed(b, [T, T, T], now=100.0)
        assert b.cooldown_s == CFG.base_cooldown_s


class TestEpochs:
    def test_old_success_does_not_close_a_reopened_breaker(self) -> None:
        b, adm = admit(closed_breaker(CFG), CFG, 0.0)
        assert adm.permit is not None
        b = feed(b, [T, T, T])
        assert record(b, CFG, adm.permit, S, 1.0) == b

    def test_old_failure_does_not_reopen_a_closed_breaker(self) -> None:
        b, adm = admit(closed_breaker(CFG), CFG, 0.0)
        assert adm.permit is not None
        b = feed(b, [T, T, T], now=0.0)
        b, p = half_open_probe(b, 30.0)
        b = record(b, CFG, p, S, 30.0)
        b, p = half_open_probe(b, 31.0)
        b = record(b, CFG, p, S, 31.0)
        assert b.state is BreakerState.CLOSED
        assert record(b, CFG, adm.permit, F, 32.0) == b


class TestObservedState:
    def test_open_past_cooldown_reads_half_open_without_changing_it(self) -> None:
        b = open_breaker(now=0.0)
        assert observed_state(b, CFG, 29.0) is BreakerState.OPEN
        assert observed_state(b, CFG, 30.0) is BreakerState.HALF_OPEN
        assert b.state is BreakerState.OPEN

    def test_closed_and_half_open_read_as_themselves(self) -> None:
        assert observed_state(closed_breaker(CFG), CFG, 0.0) is BreakerState.CLOSED
        b, _ = half_open_probe(open_breaker(), 30.0)
        assert observed_state(b, CFG, 31.0) is BreakerState.HALF_OPEN


class TestClock:
    def test_clock_going_backwards_behaves_as_no_time_passed(self) -> None:
        b = open_breaker(now=100.0)
        _, adm = admit(b, CFG, 50.0)
        assert not adm.allowed
        assert adm.retry_after_s == pytest.approx(30.0)

    def test_backwards_jump_does_not_extend_the_cooldown(self) -> None:
        b = open_breaker(now=100.0)
        b, adm = admit(b, CFG, 50.0)  # clock jumped back 50 s
        assert adm.retry_after_s == pytest.approx(30.0)
        _, adm = admit(b, CFG, 80.0)  # 30 s after the jump
        assert adm.allowed

    def test_backwards_jump_does_not_extend_the_probe_lease(self) -> None:
        b, _ = half_open_probe(open_breaker(), 1000.0)
        b, adm = admit(b, CFG, 500.0)
        assert not adm.allowed
        _, adm = admit(b, CFG, 500.0 + CFG.probe_lease_s)
        assert adm.allowed


class TestPurity:
    def test_snapshots_are_frozen(self) -> None:
        b = closed_breaker(CFG)
        with pytest.raises(FrozenInstanceError):
            b.state = BreakerState.OPEN  # type: ignore[misc]

    def test_record_returns_a_new_snapshot_and_leaves_the_input(self) -> None:
        b, adm = admit(closed_breaker(CFG), CFG, 0.0)
        assert adm.permit is not None
        before = replace(b)
        after = record(b, CFG, adm.permit, F, 0.0)
        assert b == before
        assert after is not b

    def test_module_imports_no_io(self) -> None:
        tree = ast.parse(Path(breaker_module.__file__).read_text())
        roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        assert roots <= {"__future__", "dataclasses", "enum", "typing"}


class TestConfigValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"window_size": 0},
            {"min_calls": 0},
            {"min_calls": 21},
            {"failure_ratio": 0.0},
            {"failure_ratio": 1.1},
            {"consecutive_timeouts": 0},
            {"base_cooldown_s": 0.0},
            {"base_cooldown_s": -1.0},
            {"max_cooldown_s": 10.0},
            {"close_after_successes": 0},
            {"probe_lease_s": 0.0},
        ],
    )
    def test_bad_values_raise(self, kwargs: dict[str, float]) -> None:
        with pytest.raises(ValueError):
            BreakerConfig(**kwargs)  # type: ignore[arg-type]

    def test_defaults_match_the_design(self) -> None:
        c = BreakerConfig()
        assert (c.window_size, c.min_calls, c.failure_ratio, c.consecutive_timeouts) == (
            20,
            10,
            0.5,
            3,
        )
        assert (c.base_cooldown_s, c.max_cooldown_s, c.close_after_successes) == (30.0, 300.0, 2)


def test_random_walk_keeps_invariants() -> None:
    rng = random.Random(61)  # noqa: S311 - seeded test data, not security
    b = closed_breaker(CFG)
    now = 0.0
    in_flight: list[Permit] = []
    for _ in range(10_000):
        now += rng.choice([0.0, 0.5, 5.0, 40.0, 130.0])
        if in_flight and rng.random() < 0.5:
            permit = in_flight.pop(rng.randrange(len(in_flight)))
            b = record(b, CFG, permit, rng.choice([S, S, F, T, IGN]), now)
        else:
            b, adm = admit(b, CFG, now)
            if adm.allowed:
                assert adm.permit is not None
                in_flight.append(adm.permit)
            else:
                assert adm.retry_after_s is not None and adm.retry_after_s >= 1.0
        assert len(b.window) <= CFG.window_size
        assert CFG.base_cooldown_s <= b.cooldown_s <= CFG.max_cooldown_s
        live_probes = [p for p in in_flight if p.probe and p.epoch == b.epoch]
        assert len(live_probes) <= 1
        if b.state is BreakerState.CLOSED:
            assert b.probe_started_at is None
