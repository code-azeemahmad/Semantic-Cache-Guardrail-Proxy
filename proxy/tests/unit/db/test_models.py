"""Schema checks for gateway.db.models against docs/database.md section 1 (no database needed)."""

from typing import Any

import pytest
from sqlalchemy import CheckConstraint, Index, Table, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from gateway.db.models import (
    CACHE_STATUSES,
    INJECTION_MODES,
    OUTCOMES,
    OUTPUT_MODES,
    PII_MODES,
    TENANT_STATUSES,
    Base,
)

DIALECT = postgresql.dialect()  # type: ignore[no-untyped-call]


def table(name: str) -> Table:
    return Base.metadata.tables[name]


def ddl(name: str) -> str:
    return str(CreateTable(table(name)).compile(dialect=DIALECT))


def column_types(name: str) -> dict[str, str]:
    return {c.name: c.type.compile(dialect=DIALECT) for c in table(name).columns}


def server_default(name: str, column: str) -> str | None:
    default: Any = table(name).columns[column].server_default
    if default is None:
        return None
    return str(
        default.arg.compile(dialect=DIALECT) if hasattr(default.arg, "compile") else default.arg
    )


def check_texts(name: str) -> list[str]:
    return [str(c.sqltext) for c in table(name).constraints if isinstance(c, CheckConstraint)]


def test_metadata_has_exactly_the_four_documented_tables() -> None:
    assert set(Base.metadata.tables) == {"tenants", "api_keys", "policies", "requests"}


def test_tenants_columns_and_defaults() -> None:
    assert column_types("tenants") == {
        "id": "UUID",
        "name": "TEXT",
        "status": "TEXT",
        "cache_ns": "INTEGER",
        "created_at": "TIMESTAMP WITH TIME ZONE",
    }
    assert server_default("tenants", "id") == "gen_random_uuid()"
    assert server_default("tenants", "status") == "active"
    assert server_default("tenants", "cache_ns") == "1"
    assert server_default("tenants", "created_at") == "now()"
    assert table("tenants").columns["name"].unique
    assert all(not c.nullable for c in table("tenants").columns)


def test_tenant_status_is_constrained_to_documented_values() -> None:
    assert TENANT_STATUSES == ("active", "suspended")
    assert any("status IN ('active', 'suspended')" in t for t in check_texts("tenants"))
    assert "cache_ns >= 1" in check_texts("tenants")


def test_key_hash_must_be_lowercase_hex() -> None:
    assert "key_hash ~ '^[0-9a-f]{64}$'" in check_texts("api_keys")


def test_prefix_is_the_8_char_display_prefix_only() -> None:
    assert "prefix ~ '^sk-[0-9A-Za-z]{5}$'" in check_texts("api_keys")


def test_api_keys_columns() -> None:
    assert column_types("api_keys") == {
        "id": "UUID",
        "tenant_id": "UUID",
        "key_hash": "CHAR(64)",
        "prefix": "VARCHAR(12)",
        "name": "TEXT",
        "created_at": "TIMESTAMP WITH TIME ZONE",
        "last_used_at": "TIMESTAMP WITH TIME ZONE",
        "revoked_at": "TIMESTAMP WITH TIME ZONE",
    }
    cols = table("api_keys").columns
    assert cols["last_used_at"].nullable
    assert cols["revoked_at"].nullable
    assert not cols["key_hash"].nullable
    assert cols["key_hash"].unique
    assert cols["tenant_id"].index


def test_api_keys_cascade_with_tenant() -> None:
    (fk,) = table("api_keys").foreign_keys
    assert fk.target_fullname == "tenants.id"
    assert fk.ondelete == "CASCADE"


POLICY_DEFAULTS = {
    "rpm": "60",
    "burst": "10",
    "daily_token_budget": "200000",
    "max_prompt_tokens": "3000",
    "pii_mode": "redact",
    "injection_mode": "flag",
    "banned_patterns": "'{}'::text[]",
    "cache_enabled": "true",
    "semantic_enabled": "true",
    "similarity_threshold": "0.90",
    "verify_band": "0.0",
    "max_cache_temperature": "0.3",
    "exact_ttl_seconds": "3600",
    "semantic_ttl_seconds": "86400",
    "output_mode": "streaming",
    "updated_at": "now()",
}


@pytest.mark.parametrize(("column", "expected"), sorted(POLICY_DEFAULTS.items()))
def test_policy_server_defaults_match_database_md(column: str, expected: str) -> None:
    assert server_default("policies", column) == expected


def test_policies_is_one_row_per_tenant() -> None:
    policies = table("policies")
    assert [c.name for c in policies.primary_key.columns] == ["tenant_id"]
    (fk,) = policies.foreign_keys
    assert fk.target_fullname == "tenants.id"
    assert fk.ondelete == "CASCADE"
    assert set(policies.columns.keys()) == {"tenant_id", *POLICY_DEFAULTS}
    assert all(not c.nullable for c in policies.columns)


def test_policy_mode_and_range_checks() -> None:
    assert PII_MODES == ("off", "flag", "redact", "block")
    assert INJECTION_MODES == ("off", "flag", "block")
    assert OUTPUT_MODES == ("streaming", "buffered")
    checks = " | ".join(check_texts("policies"))
    assert "similarity_threshold >= 0.5 AND similarity_threshold <= 1.0" in checks
    assert "pii_mode IN ('off', 'flag', 'redact', 'block')" in checks
    assert "injection_mode IN ('off', 'flag', 'block')" in checks
    assert "output_mode IN ('streaming', 'buffered')" in checks
    for positive in (
        "rpm",
        "burst",
        "daily_token_budget",
        "max_prompt_tokens",
        "exact_ttl_seconds",
        "semantic_ttl_seconds",
    ):
        assert f"{positive} > 0" in checks
    assert "verify_band >= 0" in checks
    assert "max_cache_temperature >= 0" in checks


def test_requests_columns() -> None:
    assert column_types("requests") == {
        "id": "BIGINT",
        "request_id": "UUID",
        "client_request_id": "UUID",
        "tenant_id": "UUID",
        "api_key_id": "UUID",
        "created_at": "TIMESTAMP WITH TIME ZONE",
        "model_requested": "TEXT",
        "model_used": "TEXT",
        "cache_status": "TEXT",
        "similarity": "FLOAT",
        "status_code": "INTEGER",
        "outcome": "TEXT",
        "stream": "BOOLEAN",
        "latency_ms": "INTEGER",
        "ttft_ms": "INTEGER",
        "queue_wait_ms": "INTEGER",
        "tokens_in": "INTEGER",
        "tokens_out": "INTEGER",
        "guardrail_flags": "JSONB",
        "error_code": "TEXT",
    }
    assert "GENERATED BY DEFAULT AS IDENTITY" in ddl("requests")
    cols = table("requests").columns
    assert cols["request_id"].unique
    assert not cols["client_request_id"].unique
    nullable_columns = (
        "client_request_id",
        "model_used",
        "cache_status",  # 0003: ended before the cache step
        "similarity",
        "ttft_ms",
        "error_code",
    )
    for nullable in nullable_columns:
        assert cols[nullable].nullable, nullable


def test_requests_log_has_no_foreign_keys() -> None:
    # Append-only log: rows outlive the tenant or key they mention.
    assert not table("requests").foreign_keys


def test_requests_value_sets_are_checked() -> None:
    assert CACHE_STATUSES == ("hit_l1", "hit_l2", "miss", "bypass", "ineligible")
    assert OUTCOMES == (
        "ok",
        "blocked",
        "rate_limited",
        "overloaded",
        "upstream_error",
        "client_cancelled",
        "invalid_request",
        "error",
    )
    checks = " | ".join(check_texts("requests"))
    assert "cache_status IN ('hit_l1', 'hit_l2', 'miss', 'bypass', 'ineligible')" in checks
    assert "outcome IN ('ok', 'blocked', 'rate_limited'" in checks
    assert "jsonb_typeof(guardrail_flags) = 'object'" in checks


def index_sql(name: str) -> dict[str, str]:
    return {
        str(i.name): str(CreateIndex(i).compile(dialect=DIALECT))
        for i in table(name).indexes
        if isinstance(i, Index)
    }


def test_requests_indexes() -> None:
    sql = index_sql("requests")
    assert set(sql) == {
        "ix_requests_tenant_created",
        "ix_requests_created_at",
        "ix_requests_tenant_created_not_ok",
    }
    assert "(tenant_id, created_at DESC)" in sql["ix_requests_tenant_created"]
    assert "(created_at)" in sql["ix_requests_created_at"]
    assert "WHERE outcome <> 'ok'" in sql["ix_requests_tenant_created_not_ok"]


def test_constraint_names_follow_the_naming_convention() -> None:
    for t in Base.metadata.sorted_tables:
        for c in t.constraints:
            if isinstance(c, CheckConstraint | UniqueConstraint):
                assert str(c.name).startswith(("ck_", "uq_")), c.name
