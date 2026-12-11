"""Circuit-breaker state machine (docs/design.md section 6). Pure: no I/O, no clock.

One immutable `Breaker` snapshot per upstream model. `admit` and `record` return a new
snapshot; the router (T6.2) owns the mutable cell that holds the current one and passes
`now` (a monotonic float, seconds). A clock that goes backwards behaves as if no time passed.

- closed: calls pass; a rolling window of the last `window_size` calls opens the breaker at
  `min_calls` calls with >= `failure_ratio` failures, or after `consecutive_timeouts` timeouts
  in a row.
- open: calls are rejected with the remaining cooldown. Once it has passed, the next `admit`
  moves to half-open (lazily; `observed_state` shows it without changing anything).
- half-open: one probe at a time. `close_after_successes` probe successes close the breaker;
  a probe failure or timeout reopens it with the cooldown doubled, up to `max_cooldown_s`.
  A probe that never reports gives up its slot after `probe_lease_s` (set above the
  total timeout, so a probe that times out still reports in time).

Every state change bumps `epoch`, and so does every probe start and every finished probe,
so a permit counts once. A `Permit` carries the epoch
it was issued in; `record` ignores a permit from an older epoch, so a slow call admitted
while the breaker was closed cannot reopen or close it after the fact.

The router maps provider outcomes to `Outcome`: a timeout is `TIMEOUT`, an error that counts
against the upstream is `FAILURE`, and a client 4xx, Ollama's overloaded 503 or a client
disconnect is `IGNORED`. This module does not import the provider errors.

The caller must store the returned snapshot before its next `await` and report every permit
exactly once, on every exit (a cancelled call or a client disconnect is `IGNORED`): a permit
never reported blocks the probe slot for the whole lease.
"""

from dataclasses import dataclass, replace
from enum import StrEnum


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class Outcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    TIMEOUT = "timeout"
    IGNORED = "ignored"


@dataclass(frozen=True)
class BreakerConfig:
    window_size: int = 20
    min_calls: int = 10
    failure_ratio: float = 0.5
    consecutive_timeouts: int = 3
    base_cooldown_s: float = 30.0
    max_cooldown_s: float = 300.0
    close_after_successes: int = 2
    probe_lease_s: float = 150.0  # above TOTAL_TIMEOUT_S, so a timed-out probe still reports

    def __post_init__(self) -> None:
        problems = [
            (self.window_size < 1, "window_size must be >= 1"),
            (self.min_calls < 1, "min_calls must be >= 1"),
            (self.min_calls > self.window_size, "min_calls must be <= window_size"),
            (not 0 < self.failure_ratio <= 1, "failure_ratio must be in (0, 1]"),
            (self.consecutive_timeouts < 1, "consecutive_timeouts must be >= 1"),
            (self.base_cooldown_s <= 0, "base_cooldown_s must be > 0"),
            (self.max_cooldown_s < self.base_cooldown_s, "max_cooldown_s must be >= base"),
            (self.close_after_successes < 1, "close_after_successes must be >= 1"),
            (self.probe_lease_s <= 0, "probe_lease_s must be > 0"),
        ]
        for bad, message in problems:
            if bad:
                raise ValueError(message)


@dataclass(frozen=True)
class Permit:
    epoch: int
    probe: bool


@dataclass(frozen=True)
class Admission:
    allowed: bool
    state: BreakerState
    permit: Permit | None = None
    retry_after_s: float | None = None


@dataclass(frozen=True)
class Breaker:
    state: BreakerState
    epoch: int
    cooldown_s: float
    window: tuple[bool, ...] = ()  # True = failure, oldest first
    timeout_streak: int = 0
    opened_at: float = 0.0
    probe_successes: int = 0
    probe_started_at: float | None = None


MIN_RETRY_AFTER_S = 1.0
MAX_PROBE_RETRY_AFTER_S = 5.0  # a half-open rejection: the probe usually ends well before its lease


def closed_breaker(config: BreakerConfig) -> Breaker:
    return Breaker(state=BreakerState.CLOSED, epoch=0, cooldown_s=config.base_cooldown_s)


def _elapsed(since: float, now: float) -> float:
    return max(0.0, now - since)


def _remaining(total: float, since: float, now: float) -> float:
    return max(MIN_RETRY_AFTER_S, total - _elapsed(since, now))


def observed_state(b: Breaker, config: BreakerConfig, now: float) -> BreakerState:
    """The state a metric should show: an open breaker past its cooldown is half-open."""
    if b.state is BreakerState.OPEN and _elapsed(b.opened_at, now) >= b.cooldown_s:
        return BreakerState.HALF_OPEN
    return b.state


def _start_probe(b: Breaker, now: float) -> tuple[Breaker, Admission]:
    started = replace(
        b,
        state=BreakerState.HALF_OPEN,
        epoch=b.epoch + 1,
        probe_started_at=now,
    )
    permit = Permit(epoch=started.epoch, probe=True)
    return started, Admission(True, BreakerState.HALF_OPEN, permit)


def _clamp_to_now(b: Breaker, now: float) -> Breaker:
    """If the clock went backwards, move timestamps back so no time counts as having passed."""
    if b.state is BreakerState.OPEN and b.opened_at > now:
        return replace(b, opened_at=now)
    if b.probe_started_at is not None and b.probe_started_at > now:
        return replace(b, probe_started_at=now)
    return b


def admit(b: Breaker, config: BreakerConfig, now: float) -> tuple[Breaker, Admission]:
    b = _clamp_to_now(b, now)
    if b.state is BreakerState.CLOSED:
        return b, Admission(True, BreakerState.CLOSED, Permit(epoch=b.epoch, probe=False))

    if b.state is BreakerState.OPEN:
        if _elapsed(b.opened_at, now) >= b.cooldown_s:
            return _start_probe(replace(b, probe_successes=0, probe_started_at=None), now)
        retry = _remaining(b.cooldown_s, b.opened_at, now)
        return b, Admission(False, BreakerState.OPEN, retry_after_s=retry)

    if b.probe_started_at is None or _elapsed(b.probe_started_at, now) >= config.probe_lease_s:
        return _start_probe(b, now)
    retry = min(MAX_PROBE_RETRY_AFTER_S, _remaining(config.probe_lease_s, b.probe_started_at, now))
    return b, Admission(False, BreakerState.HALF_OPEN, retry_after_s=retry)


def _open(b: Breaker, cooldown_s: float, now: float) -> Breaker:
    return Breaker(
        state=BreakerState.OPEN,
        epoch=b.epoch + 1,
        cooldown_s=cooldown_s,
        opened_at=now,
    )


def _record_closed(b: Breaker, config: BreakerConfig, outcome: Outcome, now: float) -> Breaker:
    if outcome is Outcome.IGNORED:
        return b
    failed = outcome is not Outcome.SUCCESS
    window = (*b.window, failed)[-config.window_size :]
    streak = b.timeout_streak + 1 if outcome is Outcome.TIMEOUT else 0
    too_many_failures = (
        len(window) >= config.min_calls and sum(window) / len(window) >= config.failure_ratio
    )
    if streak >= config.consecutive_timeouts or too_many_failures:
        return _open(b, config.base_cooldown_s, now)
    return replace(b, window=window, timeout_streak=streak)


def _record_probe(b: Breaker, config: BreakerConfig, outcome: Outcome, now: float) -> Breaker:
    if outcome is Outcome.IGNORED:
        return replace(b, epoch=b.epoch + 1, probe_started_at=None)
    if outcome is Outcome.SUCCESS:
        successes = b.probe_successes + 1
        if successes >= config.close_after_successes:
            return Breaker(
                state=BreakerState.CLOSED,
                epoch=b.epoch + 1,
                cooldown_s=config.base_cooldown_s,
            )
        return replace(b, epoch=b.epoch + 1, probe_successes=successes, probe_started_at=None)
    return _open(b, min(b.cooldown_s * 2, config.max_cooldown_s), now)


def record(
    b: Breaker, config: BreakerConfig, permit: Permit, outcome: Outcome, now: float
) -> Breaker:
    """Fold one finished call into the breaker; a permit from an older epoch changes nothing."""
    if permit.epoch != b.epoch:
        return b
    if b.state is BreakerState.CLOSED and not permit.probe:
        return _record_closed(b, config, outcome, now)
    if b.state is BreakerState.HALF_OPEN and permit.probe:
        return _record_probe(b, config, outcome, now)
    return b
