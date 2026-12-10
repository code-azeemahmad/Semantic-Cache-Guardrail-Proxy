"""api_keys.prefix holds only the 8-char display prefix ("sk-" + 5 base62 chars).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10

Hand-written: Alembic autogenerate does not detect CHECK constraints.
Never edit this file once it is applied: write a new migration (docs/database.md).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_check_constraint(
        op.f("ck_api_keys_prefix_format"), "api_keys", "prefix ~ '^sk-[0-9A-Za-z]{5}$'"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_api_keys_prefix_format"), "api_keys", type_="check")
