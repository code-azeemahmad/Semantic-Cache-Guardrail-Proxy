import datetime
import uuid

from gateway.ratelimit.keys import budget_key, utc_day

TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")


def test_budget_key_layout_matches_database_md() -> None:
    assert budget_key(TENANT, datetime.date(2026, 12, 10)) == f"budget:{TENANT}:20261210"


def test_utc_day_uses_utc_not_local_time() -> None:
    late = datetime.datetime(
        2026, 12, 10, 23, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=-5))
    )
    assert utc_day(late) == datetime.date(2026, 12, 11)
