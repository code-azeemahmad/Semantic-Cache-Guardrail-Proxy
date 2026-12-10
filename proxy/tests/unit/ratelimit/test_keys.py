import datetime
import uuid

from gateway.ratelimit.keys import budget_key, ms_until_next_utc_day, rate_key, utc_day

TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")


def test_budget_key_layout_matches_database_md() -> None:
    assert budget_key(TENANT, datetime.date(2026, 12, 10)) == f"budget:{TENANT}:20261210"


def test_utc_day_uses_utc_not_local_time() -> None:
    late = datetime.datetime(
        2026, 12, 10, 23, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=-5))
    )
    assert utc_day(late) == datetime.date(2026, 12, 11)


def test_rate_key_layout_matches_database_md() -> None:
    assert rate_key(TENANT) == f"rl:{TENANT}"


def test_ms_until_next_utc_day() -> None:
    midnight = int(datetime.datetime(2026, 12, 11, tzinfo=datetime.UTC).timestamp() * 1000)
    assert ms_until_next_utc_day(midnight - 1500) == 1500
    assert ms_until_next_utc_day(midnight) == 86_400_000  # at 00:00 the new day just began
