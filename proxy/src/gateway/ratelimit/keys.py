"""Redis key names for limits and budgets (docs/database.md section 2). Pure."""

import datetime
import uuid


def utc_day(now: datetime.datetime) -> datetime.date:
    """Budgets reset at 00:00 UTC."""
    return now.astimezone(datetime.UTC).date()


def budget_key(tenant_id: uuid.UUID, day: datetime.date) -> str:
    return f"budget:{tenant_id}:{day:%Y%m%d}"
