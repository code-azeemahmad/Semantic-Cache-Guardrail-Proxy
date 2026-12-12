"""requests: cache_status nullable, outcomes invalid_request and error (T7.2).

Every authenticated chat request gets a log row, including those that end before the cache
step (429, guardrail block, 400: no cache status) and those that fail with a 400 or a gateway
bug (500), which the 0001 outcome set could not name.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-12

Hand-written: Alembic autogenerate does not detect CHECK constraints.
Never edit this file once it is applied: write a new migration (docs/database.md).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_OUTCOMES = (
    "outcome IN ('ok', 'blocked', 'rate_limited', 'overloaded', 'upstream_error', "
    "'client_cancelled')"
)
NEW_OUTCOMES = (
    "outcome IN ('ok', 'blocked', 'rate_limited', 'overloaded', 'upstream_error', "
    "'client_cancelled', 'invalid_request', 'error')"
)


def upgrade() -> None:
    op.drop_constraint(op.f("ck_requests_outcome"), "requests", type_="check")
    op.create_check_constraint(op.f("ck_requests_outcome"), "requests", NEW_OUTCOMES)
    op.alter_column("requests", "cache_status", existing_type=sa.Text(), nullable=True)


def downgrade() -> None:
    # Lossy by necessity: rows the 0001 schema cannot hold are deleted (the log is a 30-day
    # operational record, not an audit trail).
    op.execute(
        "DELETE FROM requests WHERE cache_status IS NULL OR outcome IN ('invalid_request', 'error')"
    )
    op.alter_column("requests", "cache_status", existing_type=sa.Text(), nullable=False)
    op.drop_constraint(op.f("ck_requests_outcome"), "requests", type_="check")
    op.create_check_constraint(op.f("ck_requests_outcome"), "requests", OLD_OUTCOMES)
