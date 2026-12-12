"""Postgres schema: tenants, api_keys, policies and the requests log (docs/database.md section 1).

Defaults live on the server (server_default) so rows created by any client, including
psql and the seed scripts, get the documented values. Modes that weaken protection
(`off`) are allowed values but never defaults.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

TENANT_STATUSES = ("active", "suspended")
PII_MODES = ("off", "flag", "redact", "block")
INJECTION_MODES = ("off", "flag", "block")
OUTPUT_MODES = ("streaming", "buffered")
CACHE_STATUSES = ("hit_l1", "hit_l2", "miss", "bypass", "ineligible")
OUTCOMES = (
    "ok",
    "blocked",
    "rate_limited",
    "overloaded",
    "upstream_error",
    "client_cancelled",
    "invalid_request",  # 0003: a 400 other than a guardrail block
    "error",  # 0003: a gateway bug (500)
)

# Stable constraint names keep autogenerate diffs and downgrades predictable.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _in(column: str, values: tuple[str, ...]) -> str:
    """SQL `column IN (...)` over fixed, code-defined literals (never user input)."""
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


def _now() -> Any:
    return func.now()


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Tenant(Base):
    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint(_in("status", TENANT_STATUSES), name="status"),
        # Flush only ever increments; a namespace below 1 would collide with fresh tenants.
        CheckConstraint("cache_ns >= 1", name="cache_ns_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=func.gen_random_uuid()
    )
    name: Mapped[str] = mapped_column(Text, unique=True)
    status: Mapped[str] = mapped_column(Text, server_default="active")
    # Incremented to flush the tenant's cache (keys embed the namespace).
    cache_ns: Mapped[int] = mapped_column(Integer, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class ApiKey(Base):
    __tablename__ = "api_keys"
    # Lowercase hex only: two spellings of one digest must not both pass the UNIQUE check.
    __table_args__ = (
        CheckConstraint("key_hash ~ '^[0-9a-f]{64}$'", name="key_hash_hex"),
        # Display prefix only: "sk-" + 5 base62 chars (gateway.auth.keys.PREFIX_LENGTH).
        CheckConstraint("prefix ~ '^sk-[0-9A-Za-z]{5}$'", name="prefix_format"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=func.gen_random_uuid()
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    key_hash: Mapped[str] = mapped_column(CHAR(64), unique=True)  # HMAC-SHA256 hex
    prefix: Mapped[str] = mapped_column(String(12))  # display prefix only
    name: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Policy(Base):
    __tablename__ = "policies"
    __table_args__ = (
        CheckConstraint(
            "similarity_threshold >= 0.5 AND similarity_threshold <= 1.0",
            name="similarity_threshold_range",
        ),
        CheckConstraint(_in("pii_mode", PII_MODES), name="pii_mode"),
        CheckConstraint(_in("injection_mode", INJECTION_MODES), name="injection_mode"),
        CheckConstraint(_in("output_mode", OUTPUT_MODES), name="output_mode"),
        CheckConstraint("rpm > 0", name="rpm_positive"),
        CheckConstraint("burst > 0", name="burst_positive"),
        CheckConstraint("daily_token_budget > 0", name="daily_token_budget_positive"),
        CheckConstraint("max_prompt_tokens > 0", name="max_prompt_tokens_positive"),
        CheckConstraint("exact_ttl_seconds > 0", name="exact_ttl_seconds_positive"),
        CheckConstraint("semantic_ttl_seconds > 0", name="semantic_ttl_seconds_positive"),
        CheckConstraint("verify_band >= 0", name="verify_band_nonnegative"),
        CheckConstraint("max_cache_temperature >= 0", name="max_cache_temperature_nonnegative"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    rpm: Mapped[int] = mapped_column(Integer, server_default="60")
    burst: Mapped[int] = mapped_column(Integer, server_default="10")
    daily_token_budget: Mapped[int] = mapped_column(Integer, server_default="200000")
    max_prompt_tokens: Mapped[int] = mapped_column(Integer, server_default="3000")
    pii_mode: Mapped[str] = mapped_column(Text, server_default="redact")
    injection_mode: Mapped[str] = mapped_column(Text, server_default="flag")
    banned_patterns: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'::text[]")
    )
    cache_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    semantic_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    # Provisional until ADR-007 is final (Phase 8 sweep).
    similarity_threshold: Mapped[float] = mapped_column(Float, server_default="0.90")
    verify_band: Mapped[float] = mapped_column(Float, server_default="0.0")
    max_cache_temperature: Mapped[float] = mapped_column(Float, server_default="0.3")
    exact_ttl_seconds: Mapped[int] = mapped_column(Integer, server_default="3600")
    semantic_ttl_seconds: Mapped[int] = mapped_column(Integer, server_default="86400")
    output_mode: Mapped[str] = mapped_column(Text, server_default="streaming")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class RequestLog(Base):
    """Append-only request log. No foreign keys: rows outlive the tenant or key they name.

    Never holds prompt or answer text; guardrail_flags holds categories and actions only.
    """

    __tablename__ = "requests"
    __table_args__ = (
        CheckConstraint(_in("cache_status", CACHE_STATUSES), name="cache_status"),
        CheckConstraint(_in("outcome", OUTCOMES), name="outcome"),
        CheckConstraint("jsonb_typeof(guardrail_flags) = 'object'", name="guardrail_flags_object"),
        Index("ix_requests_tenant_created", "tenant_id", text("created_at DESC")),
        Index("ix_requests_created_at", "created_at"),
        Index(
            "ix_requests_tenant_created_not_ok",
            "tenant_id",
            "created_at",
            postgresql_where=text("outcome <> 'ok'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)
    # Client's X-Request-Id when it was a valid UUID; correlation only, retries repeat it.
    client_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    api_key_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    model_requested: Mapped[str] = mapped_column(Text)
    model_used: Mapped[str | None] = mapped_column(Text)  # null on cache hit
    cache_status: Mapped[str | None] = mapped_column(Text)  # null: ended before the cache step
    similarity: Mapped[float | None] = mapped_column(Float)  # L2 only
    status_code: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(Text)
    stream: Mapped[bool] = mapped_column(Boolean)
    latency_ms: Mapped[int] = mapped_column(Integer)
    ttft_ms: Mapped[int | None] = mapped_column(Integer)
    queue_wait_ms: Mapped[int] = mapped_column(Integer)
    tokens_in: Mapped[int] = mapped_column(Integer)
    tokens_out: Mapped[int] = mapped_column(Integer)
    guardrail_flags: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    error_code: Mapped[str | None] = mapped_column(Text)
