"""Initial schema: tenants, api_keys, policies, requests (docs/database.md section 1).

Revision ID: 0001
Revises:
Create Date: 2026-12-10 13:55:02.178843

Never edit this file once it is applied: write a new migration (docs/database.md).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "requests",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("client_request_id", sa.Uuid(), nullable=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("api_key_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("model_requested", sa.Text(), nullable=False),
        sa.Column("model_used", sa.Text(), nullable=True),
        sa.Column("cache_status", sa.Text(), nullable=False),
        sa.Column("similarity", sa.Float(), nullable=True),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("stream", sa.Boolean(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("ttft_ms", sa.Integer(), nullable=True),
        sa.Column("queue_wait_ms", sa.Integer(), nullable=False),
        sa.Column("tokens_in", sa.Integer(), nullable=False),
        sa.Column("tokens_out", sa.Integer(), nullable=False),
        sa.Column(
            "guardrail_flags",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "cache_status IN ('hit_l1', 'hit_l2', 'miss', 'bypass', 'ineligible')",
            name=op.f("ck_requests_cache_status"),
        ),
        sa.CheckConstraint(
            "outcome IN ('ok', 'blocked', 'rate_limited', 'overloaded', 'upstream_error', "
            "'client_cancelled')",
            name=op.f("ck_requests_outcome"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(guardrail_flags) = 'object'",
            name=op.f("ck_requests_guardrail_flags_object"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_requests")),
        sa.UniqueConstraint("request_id", name=op.f("uq_requests_request_id")),
    )
    op.create_index("ix_requests_created_at", "requests", ["created_at"], unique=False)
    op.create_index(
        "ix_requests_tenant_created",
        "requests",
        ["tenant_id", sa.literal_column("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_requests_tenant_created_not_ok",
        "requests",
        ["tenant_id", "created_at"],
        unique=False,
        postgresql_where=sa.text("outcome <> 'ok'"),
    )
    op.create_table(
        "tenants",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column("cache_ns", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("cache_ns >= 1", name=op.f("ck_tenants_cache_ns_positive")),
        sa.CheckConstraint("status IN ('active', 'suspended')", name=op.f("ck_tenants_status")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenants")),
        sa.UniqueConstraint("name", name=op.f("uq_tenants_name")),
    )
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("key_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("prefix", sa.String(length=12), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("key_hash ~ '^[0-9a-f]{64}$'", name=op.f("ck_api_keys_key_hash_hex")),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_api_keys_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_keys")),
        sa.UniqueConstraint("key_hash", name=op.f("uq_api_keys_key_hash")),
    )
    op.create_index(op.f("ix_api_keys_tenant_id"), "api_keys", ["tenant_id"], unique=False)
    op.create_table(
        "policies",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("rpm", sa.Integer(), server_default="60", nullable=False),
        sa.Column("burst", sa.Integer(), server_default="10", nullable=False),
        sa.Column("daily_token_budget", sa.Integer(), server_default="200000", nullable=False),
        sa.Column("max_prompt_tokens", sa.Integer(), server_default="3000", nullable=False),
        sa.Column("pii_mode", sa.Text(), server_default="redact", nullable=False),
        sa.Column("injection_mode", sa.Text(), server_default="flag", nullable=False),
        sa.Column(
            "banned_patterns",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column("cache_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("semantic_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("similarity_threshold", sa.Float(), server_default="0.90", nullable=False),
        sa.Column("verify_band", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("max_cache_temperature", sa.Float(), server_default="0.3", nullable=False),
        sa.Column("exact_ttl_seconds", sa.Integer(), server_default="3600", nullable=False),
        sa.Column("semantic_ttl_seconds", sa.Integer(), server_default="86400", nullable=False),
        sa.Column("output_mode", sa.Text(), server_default="streaming", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "injection_mode IN ('off', 'flag', 'block')", name=op.f("ck_policies_injection_mode")
        ),
        sa.CheckConstraint(
            "output_mode IN ('streaming', 'buffered')", name=op.f("ck_policies_output_mode")
        ),
        sa.CheckConstraint(
            "pii_mode IN ('off', 'flag', 'redact', 'block')", name=op.f("ck_policies_pii_mode")
        ),
        sa.CheckConstraint("burst > 0", name=op.f("ck_policies_burst_positive")),
        sa.CheckConstraint(
            "daily_token_budget > 0", name=op.f("ck_policies_daily_token_budget_positive")
        ),
        sa.CheckConstraint(
            "exact_ttl_seconds > 0", name=op.f("ck_policies_exact_ttl_seconds_positive")
        ),
        sa.CheckConstraint(
            "max_cache_temperature >= 0", name=op.f("ck_policies_max_cache_temperature_nonnegative")
        ),
        sa.CheckConstraint(
            "max_prompt_tokens > 0", name=op.f("ck_policies_max_prompt_tokens_positive")
        ),
        sa.CheckConstraint("rpm > 0", name=op.f("ck_policies_rpm_positive")),
        sa.CheckConstraint(
            "semantic_ttl_seconds > 0", name=op.f("ck_policies_semantic_ttl_seconds_positive")
        ),
        sa.CheckConstraint(
            "similarity_threshold >= 0.5 AND similarity_threshold <= 1.0",
            name=op.f("ck_policies_similarity_threshold_range"),
        ),
        sa.CheckConstraint("verify_band >= 0", name=op.f("ck_policies_verify_band_nonnegative")),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_policies_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f("pk_policies")),
    )


def downgrade() -> None:
    op.drop_table("policies")
    op.drop_index(op.f("ix_api_keys_tenant_id"), table_name="api_keys")
    op.drop_table("api_keys")
    op.drop_table("tenants")
    op.drop_index(
        "ix_requests_tenant_created_not_ok",
        table_name="requests",
        postgresql_where=sa.text("outcome <> 'ok'"),
    )
    op.drop_index("ix_requests_tenant_created", table_name="requests")
    op.drop_index("ix_requests_created_at", table_name="requests")
    op.drop_table("requests")
