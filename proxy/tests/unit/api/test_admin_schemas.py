"""Admin request schemas: names, statuses, key names, policy ranges and patterns."""

from typing import Any

import pytest
from pydantic import ValidationError

from gateway.api.admin_schemas import (
    MAX_BANNED_PATTERNS,
    PATTERN_INVALID,
    KeyCreate,
    PolicyIn,
    TenantCreate,
    TenantStatusUpdate,
)

DEFAULT_POLICY: dict[str, Any] = {
    "rpm": 60,
    "burst": 10,
    "daily_token_budget": 200000,
    "max_prompt_tokens": 3000,
    "pii_mode": "redact",
    "injection_mode": "flag",
    "banned_patterns": [],
    "cache_enabled": True,
    "semantic_enabled": True,
    "similarity_threshold": 0.9,
    "verify_band": 0.0,
    "max_cache_temperature": 0.3,
    "exact_ttl_seconds": 3600,
    "semantic_ttl_seconds": 86400,
    "output_mode": "streaming",
}


@pytest.mark.parametrize("name", ["acme", "a", "team-1", "x_y", "a" * 63])
def test_valid_tenant_names(name: str) -> None:
    assert TenantCreate(name=name).name == name


@pytest.mark.parametrize("name", ["", "Acme", "-x", "_x", "a b", "a" * 64, "é", "a.b"])
def test_invalid_tenant_names(name: str) -> None:
    with pytest.raises(ValidationError):
        TenantCreate(name=name)


def test_requests_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        TenantCreate.model_validate({"name": "acme", "id": "x"})
    with pytest.raises(ValidationError):
        PolicyIn.model_validate({**DEFAULT_POLICY, "tenant_id": "x"})


def test_status_values() -> None:
    assert TenantStatusUpdate(status="suspended").status == "suspended"
    with pytest.raises(ValidationError):
        TenantStatusUpdate.model_validate({"status": "deleted"})


@pytest.mark.parametrize("name", ["", "x" * 101])
def test_key_name_length(name: str) -> None:
    with pytest.raises(ValidationError):
        KeyCreate(name=name)


def test_default_policy_is_valid_and_matches_database_md() -> None:
    assert PolicyIn.model_validate(DEFAULT_POLICY).model_dump() == DEFAULT_POLICY


def test_policy_put_needs_every_field() -> None:
    with pytest.raises(ValidationError):
        PolicyIn.model_validate({k: v for k, v in DEFAULT_POLICY.items() if k != "rpm"})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rpm", 0),
        ("burst", 0),
        ("daily_token_budget", 0),
        ("max_prompt_tokens", 0),
        ("max_prompt_tokens", 1_000_000),
        ("similarity_threshold", 0.49),
        ("similarity_threshold", 1.01),
        ("verify_band", -0.1),
        ("verify_band", 0.6),
        ("max_cache_temperature", -0.1),
        ("max_cache_temperature", 2.1),
        ("exact_ttl_seconds", 0),
        ("semantic_ttl_seconds", 31 * 86400),
        ("pii_mode", "loud"),
        ("injection_mode", "redact"),
        ("output_mode", "chunked"),
    ],
)
def test_policy_ranges(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        PolicyIn.model_validate({**DEFAULT_POLICY, field: value})


def test_banned_patterns_must_compile_with_a_fixed_message() -> None:
    with pytest.raises(ValidationError) as excinfo:
        PolicyIn.model_validate({**DEFAULT_POLICY, "banned_patterns": ["ok", "(unclosed"]})
    [error] = excinfo.value.errors()
    assert str(error["ctx"]["error"]) == PATTERN_INVALID


@pytest.mark.parametrize("pattern", ["a{4294967296}", "(" * 2000 + ")" * 2000])
def test_pathological_patterns_are_a_validation_error_not_a_crash(pattern: str) -> None:
    with pytest.raises(ValidationError):
        PolicyIn.model_validate({**DEFAULT_POLICY, "banned_patterns": [pattern[:200]]})
    with pytest.raises(ValidationError):
        PolicyIn.model_validate({**DEFAULT_POLICY, "banned_patterns": ["a{4294967296}"]})


@pytest.mark.parametrize("pattern", ["(?=x)y", "(?<!x)y", r"(a)\1", "x{1001}"])
def test_patterns_re2_cannot_run_are_rejected(pattern: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        PolicyIn.model_validate({**DEFAULT_POLICY, "banned_patterns": [pattern]})
    [error] = excinfo.value.errors()
    assert str(error["ctx"]["error"]) == PATTERN_INVALID


def test_backtracking_prone_but_valid_patterns_are_accepted() -> None:
    policy = PolicyIn.model_validate({**DEFAULT_POLICY, "banned_patterns": ["(a+)+$", "(?i)acme"]})

    assert policy.banned_patterns == ["(a+)+$", "(?i)acme"]


def test_banned_patterns_are_bounded() -> None:
    with pytest.raises(ValidationError):
        PolicyIn.model_validate(
            {**DEFAULT_POLICY, "banned_patterns": ["x"] * (MAX_BANNED_PATTERNS + 1)}
        )
    with pytest.raises(ValidationError):
        PolicyIn.model_validate({**DEFAULT_POLICY, "banned_patterns": ["x" * 201]})
    with pytest.raises(ValidationError):
        PolicyIn.model_validate({**DEFAULT_POLICY, "banned_patterns": [""]})
