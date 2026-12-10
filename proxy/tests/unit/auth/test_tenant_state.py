"""Tenant status and policy on every request (ADR-009, docs/design.md step 3)."""

import pytest

from gateway.api.admin_schemas import PolicyIn
from gateway.api.errors import AuthenticationError, OverloadedError, TenantSuspendedError
from gateway.auth.lookup import KeyRecord
from gateway.auth.tenant_state import TENANT_STATE_TTL_S, TenantPolicy, TenantState, tenant_key
from gateway.db.models import Policy
from tests.fakes.auth import (
    ACTIVE,
    DEFAULT_POLICY,
    TEST_ISSUED,
    TEST_KEY,
    TEST_KEY_ID,
    TEST_TENANT_ID,
    InMemoryKeyDirectory,
    InMemoryTenantCache,
    InMemoryTenantDirectory,
    make_authenticator,
)

BEARER = f"Bearer {TEST_KEY}"
SUSPENDED = TenantState(status="suspended", policy=DEFAULT_POLICY)
TENANT = str(TEST_TENANT_ID)


def tenant_stores(
    state: TenantState | None = ACTIVE,
) -> tuple[InMemoryTenantCache, InMemoryTenantDirectory]:
    directory = InMemoryTenantDirectory()
    if state is not None:
        directory.add(TEST_TENANT_ID, state)
    return InMemoryTenantCache(), directory


def test_policy_fields_match_the_table_and_the_admin_schema() -> None:
    columns = {c.name for c in Policy.__table__.columns} - {"tenant_id", "updated_at"}
    assert set(TenantPolicy.model_fields) == columns == set(PolicyIn.model_fields)


def test_cache_key_and_ttl() -> None:
    assert tenant_key(TEST_TENANT_ID) == TENANT
    assert TENANT_STATE_TTL_S == 300


async def test_active_tenant_policy_is_on_the_principal_and_cached() -> None:
    cache, directory = tenant_stores()
    auth = make_authenticator(tenant_cache=cache, tenant_directory=directory)

    for _ in range(2):
        principal = await auth.authenticate(BEARER)
        assert (principal.tenant_id, principal.key_id) == (TEST_TENANT_ID, TEST_KEY_ID)
        assert principal.policy == DEFAULT_POLICY
    assert directory.finds == 1
    assert cache.entries[TENANT] == ACTIVE and cache.ttls[TENANT] == 300


async def test_suspended_tenant_is_403() -> None:
    cache, directory = tenant_stores(SUSPENDED)
    with pytest.raises(TenantSuspendedError):
        await make_authenticator(tenant_cache=cache, tenant_directory=directory).authenticate(
            BEARER
        )
    assert cache.entries[TENANT].status == "suspended"


async def test_suspended_in_cache_wins_over_directory() -> None:
    cache, directory = tenant_stores(ACTIVE)
    cache.entries[TENANT] = SUSPENDED
    with pytest.raises(TenantSuspendedError):
        await make_authenticator(tenant_cache=cache, tenant_directory=directory).authenticate(
            BEARER
        )


async def test_missing_tenant_or_policy_fails_closed_with_401() -> None:
    cache, directory = tenant_stores(state=None)
    with pytest.raises(AuthenticationError):
        await make_authenticator(tenant_cache=cache, tenant_directory=directory).authenticate(
            BEARER
        )
    assert TENANT not in cache.entries


async def test_revoked_key_never_reaches_the_tenant_stores() -> None:
    keys = InMemoryKeyDirectory()
    keys.rows[TEST_ISSUED.key_hash] = KeyRecord(
        tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=True
    )
    cache, directory = tenant_stores()
    with pytest.raises(AuthenticationError):
        await make_authenticator(
            directory=keys, tenant_cache=cache, tenant_directory=directory
        ).authenticate(BEARER)
    assert (cache.gets, directory.finds) == (0, 0)


async def test_tenant_cache_down_falls_back_to_postgres() -> None:
    cache, directory = tenant_stores()
    cache.down = True
    principal = await make_authenticator(
        tenant_cache=cache, tenant_directory=directory
    ).authenticate(BEARER)
    assert principal.policy == DEFAULT_POLICY


async def test_tenant_directory_down_uses_cache_else_503() -> None:
    cache, directory = tenant_stores()
    directory.down = True
    with pytest.raises(OverloadedError):
        await make_authenticator(tenant_cache=cache, tenant_directory=directory).authenticate(
            BEARER
        )
    cache.entries[TENANT] = ACTIVE
    principal = await make_authenticator(
        tenant_cache=cache, tenant_directory=directory
    ).authenticate(BEARER)
    assert principal.tenant_id == TEST_TENANT_ID


def test_state_json_is_strict() -> None:
    assert TenantState.model_validate_json(ACTIVE.model_dump_json()) == ACTIVE
    with pytest.raises(ValueError):
        TenantState.model_validate_json(
            ACTIVE.model_dump_json().replace('"status":"active"', '"status":"deleted"')
        )
    with pytest.raises(ValueError):
        TenantState.model_validate_json('{"status": "active"}')
