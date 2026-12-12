"""Authenticator: header parsing, cache-then-directory lookup, outages (docs/design.md step 2,
docs/failure-modes.md FM-2/FM-3)."""

import uuid

import pytest

from gateway.api.errors import AuthenticationError, OverloadedError
from gateway.auth.freshness import AUTH_CACHE_FRESH_S, AUTH_CACHE_STALE_S
from gateway.auth.keys import generate_key
from gateway.auth.lookup import KeyRecord, Principal
from tests.fakes.auth import (
    DEFAULT_POLICY,
    TEST_ISSUED,
    TEST_KEY,
    TEST_KEY_ID,
    TEST_PEPPER,
    TEST_TENANT_ID,
    InMemoryKeyCache,
    InMemoryKeyDirectory,
    make_authenticator,
)

BEARER = f"Bearer {TEST_KEY}"
EXPECTED = Principal(
    tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, cache_ns=1, policy=DEFAULT_POLICY
)


def stores() -> tuple[InMemoryKeyCache, InMemoryKeyDirectory]:
    directory = InMemoryKeyDirectory()
    directory.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    return InMemoryKeyCache(), directory


def test_entries_are_fresh_for_5_minutes_and_kept_for_an_hour() -> None:
    assert (AUTH_CACHE_FRESH_S, AUTH_CACHE_STALE_S) == (300, 3600)


async def test_known_key_resolves_from_directory_and_fills_the_cache() -> None:
    cache, directory = stores()

    principal = await make_authenticator(cache, directory).authenticate(BEARER)

    assert principal == EXPECTED
    assert cache.entries[TEST_ISSUED.key_hash].tenant_id == TEST_TENANT_ID
    assert TEST_ISSUED.key_hash in cache.stamps


async def test_cache_hit_skips_the_directory() -> None:
    cache, directory = stores()
    auth = make_authenticator(cache, directory)
    await auth.authenticate(BEARER)

    assert await auth.authenticate(BEARER) == EXPECTED
    assert directory.finds == 1


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        TEST_KEY,  # no scheme
        f"bearer {TEST_KEY}",
        f"BEARER {TEST_KEY}",
        f"Bearer  {TEST_KEY}",
        f"Bearer {TEST_KEY} ",
        f" Bearer {TEST_KEY}",
        f"Bearer {TEST_KEY}\n",
        f"Basic {TEST_KEY}",
        "Bearer ",
        "Bearer sk-short",
        f"Bearer {TEST_KEY[:-1]}é",
    ],
)
async def test_missing_or_malformed_header_is_401_without_touching_stores(
    header: str | None,
) -> None:
    cache, directory = stores()

    with pytest.raises(AuthenticationError):
        await make_authenticator(cache, directory).authenticate(header)
    assert (cache.gets, directory.finds) == (0, 0)


async def test_unknown_key_is_401_and_not_cached() -> None:
    cache, directory = stores()
    other = generate_key(TEST_PEPPER).plaintext

    with pytest.raises(AuthenticationError):
        await make_authenticator(cache, directory).authenticate(f"Bearer {other}")
    assert cache.entries.keys() == {*()}


async def test_revoked_key_is_401_and_the_revocation_is_cached() -> None:
    cache, directory = stores()
    directory.rows[TEST_ISSUED.key_hash] = KeyRecord(
        tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=True
    )
    auth = make_authenticator(cache, directory)

    for _ in range(2):
        with pytest.raises(AuthenticationError):
            await auth.authenticate(BEARER)
    assert cache.entries[TEST_ISSUED.key_hash].revoked
    assert directory.finds == 1


async def test_revoked_in_cache_is_401_even_if_directory_says_active() -> None:
    cache, directory = stores()
    cache.entries[TEST_ISSUED.key_hash] = KeyRecord(
        tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=True
    )
    with pytest.raises(AuthenticationError):
        await make_authenticator(cache, directory).authenticate(BEARER)


async def test_every_401_has_the_same_message() -> None:
    cache, directory = stores()
    directory.rows[TEST_ISSUED.key_hash] = KeyRecord(
        tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=True
    )
    auth = make_authenticator(cache, directory)
    messages = set()
    for header in (None, "Bearer sk-x", f"Bearer {generate_key(TEST_PEPPER).plaintext}", BEARER):
        with pytest.raises(AuthenticationError) as excinfo:
            await auth.authenticate(header)
        messages.add(excinfo.value.message)
    assert messages == {AuthenticationError.default_message}


async def test_keys_sharing_a_prefix_resolve_to_their_own_tenants() -> None:
    cache, directory = InMemoryKeyCache(), InMemoryKeyDirectory()
    same = b"\x00" * 31
    a = generate_key(TEST_PEPPER, token_bytes=lambda n: same + b"\x01")
    b = generate_key(TEST_PEPPER, token_bytes=lambda n: same + b"\x02")
    assert a.prefix == b.prefix
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    directory.add(a, tenant_a, uuid.uuid4())
    directory.add(b, tenant_b, uuid.uuid4())
    auth = make_authenticator(cache, directory)

    assert (await auth.authenticate(f"Bearer {a.plaintext}")).tenant_id == tenant_a
    assert (await auth.authenticate(f"Bearer {b.plaintext}")).tenant_id == tenant_b


async def test_redis_down_falls_back_to_postgres() -> None:
    cache, directory = stores()
    cache.down = True

    assert await make_authenticator(cache, directory).authenticate(BEARER) == EXPECTED


async def test_redis_down_unknown_key_is_still_401() -> None:
    cache, directory = stores()
    cache.down = True
    with pytest.raises(AuthenticationError):
        await make_authenticator(cache, directory).authenticate(
            f"Bearer {generate_key(TEST_PEPPER).plaintext}"
        )


async def test_postgres_down_known_key_served_from_cache() -> None:
    cache, directory = stores()
    auth = make_authenticator(cache, directory)
    await auth.authenticate(BEARER)
    directory.down = True

    assert await auth.authenticate(BEARER) == EXPECTED


async def test_postgres_down_and_key_not_cached_is_503_not_401() -> None:
    cache, directory = stores()
    directory.down = True

    with pytest.raises(OverloadedError) as excinfo:
        await make_authenticator(cache, directory).authenticate(BEARER)
    assert excinfo.value.retry_after_s is not None and excinfo.value.retry_after_s > 0


async def test_both_stores_down_is_503() -> None:
    cache, directory = stores()
    cache.down = directory.down = True

    with pytest.raises(OverloadedError):
        await make_authenticator(cache, directory).authenticate(BEARER)


async def test_tenant_comes_only_from_the_stored_record() -> None:
    cache, directory = stores()
    principal = await make_authenticator(cache, directory).authenticate(BEARER)
    assert principal.tenant_id == directory.rows[TEST_ISSUED.key_hash].tenant_id


def test_principal_and_record_are_immutable() -> None:
    with pytest.raises(AttributeError):
        EXPECTED.tenant_id = uuid.uuid4()  # type: ignore[misc]
    record = KeyRecord(tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=False)
    with pytest.raises(ValueError, match="frozen"):
        record.revoked = True


def test_record_json_rejects_extra_or_missing_fields() -> None:
    good = KeyRecord(tenant_id=TEST_TENANT_ID, key_id=TEST_KEY_ID, revoked=False)
    assert KeyRecord.model_validate_json(good.model_dump_json()) == good
    with pytest.raises(ValueError):
        KeyRecord.model_validate_json('{"tenant_id": "x", "key_id": "y"}')
    with pytest.raises(ValueError):
        KeyRecord.model_validate_json(good.model_dump_json()[:-1] + ', "tenant_override": "z"}')
