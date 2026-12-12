"""Admin API through the real app lifespan on Postgres 16 + Redis 7 (testcontainers):
tenants, keys (shown once, revocation immediate), policies, usage, failure paths."""

import asyncio
import io
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.api import admin
from gateway.auth.tenant_state import TenantState
from gateway.config import Settings
from gateway.logs import configure_logging
from gateway.main import create_app
from gateway.ratelimit.keys import budget_key, utc_day
from tests.fakes.auth import TEST_ADMIN_TOKEN, TEST_PEPPER

pytestmark = pytest.mark.integration

ADMIN = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
POLICY: dict[str, Any] = {
    "rpm": 120,
    "burst": 20,
    "daily_token_budget": 50000,
    "max_prompt_tokens": 2000,
    "pii_mode": "block",
    "injection_mode": "block",
    "banned_patterns": ["(?i)secret project"],
    "cache_enabled": True,
    "semantic_enabled": False,
    "similarity_threshold": 0.95,
    "verify_band": 0.02,
    "max_cache_temperature": 0.2,
    "exact_ttl_seconds": 600,
    "semantic_ttl_seconds": 7200,
    "output_mode": "buffered",
}


@pytest.fixture
async def app(engine: AsyncEngine, database_url: str, redis_url: str) -> AsyncIterator[FastAPI]:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url=database_url,
        redis_url=redis_url,
        api_key_pepper=TEST_PEPPER,
        admin_token=TEST_ADMIN_TOKEN,
    )
    application = create_app(settings)
    async with application.router.lifespan_context(application):
        await application.state.redis.flushdb()
        yield application


@pytest.fixture
async def http(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw"
    ) as client:
        yield client


async def make_tenant(http: httpx.AsyncClient, name: str = "acme") -> dict[str, Any]:
    response = await http.post("/admin/tenants", json={"name": name}, headers=ADMIN)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def make_key(http: httpx.AsyncClient, tenant_id: str) -> dict[str, Any]:
    response = await http.post(
        f"/admin/tenants/{tenant_id}/keys", json={"name": "ci"}, headers=ADMIN
    )
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"  # the key must not be cached
    body: dict[str, Any] = response.json()
    return body


async def test_create_tenant_with_default_policy_and_reject_duplicates(
    http: httpx.AsyncClient,
) -> None:
    tenant = await make_tenant(http)

    assert (tenant["name"], tenant["status"], tenant["cache_ns"]) == ("acme", "active", 1)
    policy = (await http.get(f"/admin/tenants/{tenant['id']}/policy", headers=ADMIN)).json()
    assert (policy["rpm"], policy["pii_mode"], policy["similarity_threshold"]) == (
        60,
        "redact",
        0.9,
    )
    duplicate = await http.post("/admin/tenants", json={"name": "acme"}, headers=ADMIN)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "conflict"


async def test_key_is_shown_once_and_works_until_revoked(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    tenant = await make_tenant(http)
    created = await make_key(http, tenant["id"])
    client_auth = {"Authorization": f"Bearer {created['key']}"}

    assert created["prefix"] == created["key"][:8] and created["revoked_at"] is None
    async with engine.connect() as conn:
        stored = (await conn.execute(text("SELECT key_hash, prefix FROM api_keys"))).one()
    assert created["key"] not in stored.key_hash  # only the HMAC is stored
    assert (await http.get("/v1/models", headers=client_auth)).status_code == 200  # now cached

    revoked = await http.delete(f"/admin/keys/{created['id']}", headers=ADMIN)

    assert revoked.status_code == 200 and revoked.json()["revoked_at"] is not None
    assert "key" not in revoked.json()
    assert (await http.get("/v1/models", headers=client_auth)).status_code == 401  # immediate
    again = await http.delete(f"/admin/keys/{created['id']}", headers=ADMIN)
    assert again.json()["revoked_at"] == revoked.json()["revoked_at"]  # idempotent


async def test_revoke_with_redis_down_is_503_and_retry_succeeds(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    tenant = await make_tenant(http)
    created = await make_key(http, tenant["id"])
    real = app.state.redis
    app.state.redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
    try:
        failed = await http.delete(f"/admin/keys/{created['id']}", headers=ADMIN)
    finally:
        await app.state.redis.aclose()
        app.state.redis = real

    assert failed.status_code == 503 and int(failed.headers["retry-after"]) > 0
    assert "300 seconds" in failed.json()["error"]["message"]
    retried = await http.delete(f"/admin/keys/{created['id']}", headers=ADMIN)
    assert retried.status_code == 200
    client_auth = {"Authorization": f"Bearer {created['key']}"}
    assert (await http.get("/v1/models", headers=client_auth)).status_code == 401


async def test_keys_and_revocations_for_unknown_ids_are_404(http: httpx.AsyncClient) -> None:
    unknown = uuid.uuid4()
    for method, path, body in [
        ("POST", f"/admin/tenants/{unknown}/keys", {"name": "x"}),
        ("DELETE", f"/admin/keys/{unknown}", None),
        ("PATCH", f"/admin/tenants/{unknown}", {"status": "suspended"}),
        ("GET", f"/admin/tenants/{unknown}/policy", None),
        ("PUT", f"/admin/tenants/{unknown}/policy", POLICY),
    ]:
        response = await http.request(method, path, json=body, headers=ADMIN)
        assert response.status_code == 404, (method, path)


async def test_replace_policy_validates_and_stores_every_field(http: httpx.AsyncClient) -> None:
    tenant = await make_tenant(http)
    before = (await http.get(f"/admin/tenants/{tenant['id']}/policy", headers=ADMIN)).json()

    response = await http.put(f"/admin/tenants/{tenant['id']}/policy", json=POLICY, headers=ADMIN)

    assert response.status_code == 200
    stored = (await http.get(f"/admin/tenants/{tenant['id']}/policy", headers=ADMIN)).json()
    assert {k: stored[k] for k in POLICY} == POLICY
    assert stored["updated_at"] > before["updated_at"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"similarity_threshold": 0.3}, "similarity_threshold: is out of range"),
        ({"pii_mode": "loud"}, "pii_mode: has an unsupported value"),
        (
            {"banned_patterns": ["(unclosed"]},
            "banned_patterns: contains a pattern that is not a valid regular expression",
        ),
        ({"tenant_id": str(uuid.uuid4())}, "invalid request"),
    ],
)
async def test_invalid_policy_is_400_with_fixed_text(
    http: httpx.AsyncClient, change: dict[str, Any], message: str
) -> None:
    tenant = await make_tenant(http)
    response = await http.put(
        f"/admin/tenants/{tenant['id']}/policy", json={**POLICY, **change}, headers=ADMIN
    )
    assert response.status_code == 400
    assert response.json()["error"]["message"] == message


async def test_status_change_and_listing_with_todays_usage(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    a, b = await make_tenant(http, "a"), await make_tenant(http, "b")
    day = utc_day(datetime.now(UTC))
    await app.state.redis.set(budget_key(uuid.UUID(a["id"]), day), 1234)

    patched = await http.patch(
        f"/admin/tenants/{b['id']}", json={"status": "suspended"}, headers=ADMIN
    )
    listed = (await http.get("/admin/tenants", headers=ADMIN)).json()["data"]

    assert patched.json()["status"] == "suspended"
    assert [(t["name"], t["status"], t["tokens_today"]) for t in listed] == [
        ("a", "active", 1234),
        ("b", "suspended", 0),
    ]
    bad = await http.patch(f"/admin/tenants/{b['id']}", json={"status": "gone"}, headers=ADMIN)
    assert bad.status_code == 400


async def test_invalid_tenant_name_is_400(http: httpx.AsyncClient) -> None:
    response = await http.post("/admin/tenants", json={"name": "Acme Corp"}, headers=ADMIN)
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "name: has an unsupported format"


async def test_secrets_names_and_patterns_never_logged(
    app: FastAPI, http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    tenant = await make_tenant(http, "distinctive-customer-name")
    created = await make_key(http, tenant["id"])
    policy = {**POLICY, "banned_patterns": ["zebra-codeword-42"]}
    await http.put(f"/admin/tenants/{tenant['id']}/policy", json=policy, headers=ADMIN)
    client_auth = {"Authorization": f"Bearer {created['key']}"}
    await app.state.redis.delete(f"tenant:{tenant['id']}")  # force the Postgres read path
    for _ in range(2):  # Postgres read + write-back, then the cached state
        assert (await http.get("/v1/models", headers=client_auth)).status_code == 200
    await http.patch(f"/admin/tenants/{tenant['id']}", json={"status": "suspended"}, headers=ADMIN)
    assert (await http.get("/v1/models", headers=client_auth)).status_code == 403
    bad = await http.put(
        f"/admin/tenants/{tenant['id']}/policy",
        json={**POLICY, "banned_patterns": ["(walrus-codeword"], "walrus_field": 1},
        headers=ADMIN,
    )
    await http.delete(f"/admin/keys/{created['id']}", headers=ADMIN)
    async with engine.connect() as conn:
        key_hash = (await conn.execute(text("SELECT key_hash FROM api_keys"))).scalar_one()

    output = stream.getvalue()
    for secret in (created["key"], TEST_ADMIN_TOKEN, key_hash, "distinctive-customer-name"):
        assert secret not in output
    assert "zebra-codeword" not in output and "walrus" not in output and "walrus" not in bad.text
    events = [json.loads(line)["event"] for line in output.splitlines()]
    assert {"admin_tenant_created", "admin_key_created", "admin_key_revoked"} <= set(events)


async def test_admin_operations_stay_inside_their_tenant(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    a, b = await make_tenant(http, "a"), await make_tenant(http, "b")
    key_a, key_b = await make_key(http, a["id"]), await make_key(http, b["id"])
    auth_a = {"Authorization": f"Bearer {key_a['key']}"}
    auth_b = {"Authorization": f"Bearer {key_b['key']}"}
    for auth in (auth_a, auth_b):  # both cached in Redis first
        assert (await http.get("/v1/models", headers=auth)).status_code == 200
    principal = await app.state.authenticator.authenticate(auth_a["Authorization"])
    policy_b_before = (await http.get(f"/admin/tenants/{b['id']}/policy", headers=ADMIN)).json()

    await http.delete(f"/admin/keys/{key_a['id']}", headers=ADMIN)
    await http.put(f"/admin/tenants/{a['id']}/policy", json=POLICY, headers=ADMIN)

    assert str(principal.tenant_id) == a["id"]  # a key authenticates as its path tenant
    assert (await http.get("/v1/models", headers=auth_a)).status_code == 401
    assert (await http.get("/v1/models", headers=auth_b)).status_code == 200
    policy_b_after = (await http.get(f"/admin/tenants/{b['id']}/policy", headers=ADMIN)).json()
    assert policy_b_after == policy_b_before


async def test_suspension_and_reactivation_apply_on_the_next_request(
    http: httpx.AsyncClient,
) -> None:
    """ADR-009: a cached tenant state must not keep a suspended tenant working."""
    a, b = await make_tenant(http, "a"), await make_tenant(http, "b")
    auth_a = {"Authorization": f"Bearer {(await make_key(http, a['id']))['key']}"}
    auth_b = {"Authorization": f"Bearer {(await make_key(http, b['id']))['key']}"}
    assert (await http.get("/v1/models", headers=auth_a)).status_code == 200  # now cached

    await http.patch(f"/admin/tenants/{a['id']}", json={"status": "suspended"}, headers=ADMIN)

    suspended = await http.get("/v1/models", headers=auth_a)
    assert suspended.status_code == 403
    assert suspended.json()["error"]["code"] == "tenant_suspended"
    assert (await http.get("/v1/models", headers=auth_b)).status_code == 200  # B untouched
    await http.patch(f"/admin/tenants/{a['id']}", json={"status": "active"}, headers=ADMIN)
    assert (await http.get("/v1/models", headers=auth_a)).status_code == 200


async def test_policy_replacement_is_in_the_tenant_cache_at_once(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    a, b = await make_tenant(http, "a"), await make_tenant(http, "b")
    for tenant in (a, b):
        auth = {"Authorization": f"Bearer {(await make_key(http, tenant['id']))['key']}"}
        assert (await http.get("/v1/models", headers=auth)).status_code == 200  # cached

    await http.put(f"/admin/tenants/{a['id']}/policy", json=POLICY, headers=ADMIN)

    cached_a = json.loads(await app.state.redis.get(f"tenant:{a['id']}"))["value"]
    cached_b = json.loads(await app.state.redis.get(f"tenant:{b['id']}"))["value"]
    assert cached_a["policy"] == POLICY and cached_a["status"] == "active"
    assert cached_b["policy"]["rpm"] == 60  # B keeps its own policy
    assert 3595 <= await app.state.redis.ttl(f"tenant:{a['id']}") <= 3600  # ADR-017


async def test_suspend_with_redis_down_is_503_and_retry_succeeds(
    app: FastAPI, http: httpx.AsyncClient
) -> None:
    tenant = await make_tenant(http)
    auth = {"Authorization": f"Bearer {(await make_key(http, tenant['id']))['key']}"}
    assert (await http.get("/v1/models", headers=auth)).status_code == 200  # cached active
    real = app.state.redis
    app.state.redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
    try:
        failed = await http.patch(
            f"/admin/tenants/{tenant['id']}", json={"status": "suspended"}, headers=ADMIN
        )
    finally:
        await app.state.redis.aclose()
        app.state.redis = real

    assert failed.status_code == 503 and int(failed.headers["retry-after"]) > 0
    assert "300 seconds" in failed.json()["error"]["message"]
    retried = await http.patch(
        f"/admin/tenants/{tenant['id']}", json={"status": "suspended"}, headers=ADMIN
    )
    assert retried.status_code == 200
    assert (await http.get("/v1/models", headers=auth)).status_code == 403


async def test_a_delayed_refresh_cannot_undo_a_later_suspension(
    app: FastAPI, http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Race: the PUT re-reads `active`, stalls, the PATCH suspends; the PUT's cache write must
    not land after the PATCH's. Tenant-state writes are serialized, so the suspension wins."""
    tenant = await make_tenant(http)
    auth = {"Authorization": f"Bearer {(await make_key(http, tenant['id']))['key']}"}
    url = f"/admin/tenants/{tenant['id']}"
    stalled = False

    class SlowFirstRead(admin.PostgresTenantDirectory):
        async def find(self, key: str) -> TenantState | None:
            nonlocal stalled
            state = await super().find(key)
            if not stalled:
                stalled = True
                await asyncio.sleep(0.3)  # the PATCH runs now, unless it waits for the lock
            return state

    monkeypatch.setattr(admin, "PostgresTenantDirectory", SlowFirstRead)

    async def suspend_later() -> httpx.Response:
        await asyncio.sleep(0.1)
        return await http.patch(url, json={"status": "suspended"}, headers=ADMIN)

    put, patch = await asyncio.gather(
        http.put(f"{url}/policy", json=POLICY, headers=ADMIN), suspend_later()
    )

    assert (put.status_code, patch.status_code) == (200, 200)
    cached = json.loads(await app.state.redis.get(f"tenant:{tenant['id']}"))["value"]
    assert (cached["status"], cached["policy"]) == ("suspended", POLICY)
    assert (await http.get("/v1/models", headers=auth)).status_code == 403
