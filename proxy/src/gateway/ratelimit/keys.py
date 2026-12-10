"""Redis key names for limits and budgets (docs/database.md section 2). Pure."""

import datetime
import uuid


def utc_day(now: datetime.datetime) -> datetime.date:
    """Budgets reset at 00:00 UTC."""
    return now.astimezone(datetime.UTC).date()


def budget_key(tenant_id: uuid.UUID, day: datetime.date) -> str:
    return f"budget:{tenant_id}:{day:%Y%m%d}"


DAY_MS = 86_400_000


def rate_key(tenant_id: uuid.UUID) -> str:
    return f"rl:{tenant_id}"


def ms_until_next_utc_day(now_ms: int) -> int:
    """Time until the daily budget resets (00:00 UTC); a full day at exactly midnight."""
    return DAY_MS - now_ms % DAY_MS
