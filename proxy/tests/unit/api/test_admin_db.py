"""Admin routes with Postgres down: 503 `overloaded` with Retry-After, never a 500 (FM-3).

The request-log routes (T7.6) have their own message; tests/unit/api/test_admin_log.py.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import structlog.testing
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gateway.api.admin_db import DB_RETRY_AFTER_S, DB_UNAVAILABLE
from gateway.config import Settings
from gateway.main import create_app
from tests.fakes.auth import TEST_ADMIN_TOKEN, TEST_PEPPER, make_authenticator
from tests.fakes.ratelimit import make_rate_gate
from tests.unit.api.test_admin_schemas import DEFAULT_POLICY

ADMIN = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
UNREACHABLE_DB = "postgresql+asyncpg://user:pw@127.0.0.1:1/none"
SOME_ID = uuid.UUID(int=7)

ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("POST", "/admin/tenants", {"name": "acme"}),
    ("GET", "/admin/tenants", None),
    ("PATCH", f"/admin/tenants/{SOME_ID}", {"status": "suspended"}),
    ("POST", f"/admin/tenants/{SOME_ID}/keys", {"name": "ci"}),
    ("DELETE", f"/admin/keys/{SOME_ID}", None),
    ("GET", f"/admin/tenants/{SOME_ID}/policy", None),
    ("PUT", f"/admin/tenants/{SOME_ID}/policy", DEFAULT_POLICY),
    ("POST", f"/admin/tenants/{SOME_ID}/cache/flush", None),
]


def app() -> FastAPI:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        admin_token=TEST_ADMIN_TOKEN,
        api_key_pepper=TEST_PEPPER,
    )
    application = create_app(
        settings, authenticator=make_authenticator(), rate_gate=make_rate_gate()
    )
    engine = create_async_engine(UNREACHABLE_DB, connect_args={"timeout": 1})
    application.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
    return application


@pytest.fixture
def http() -> Iterator[TestClient]:
    with TestClient(app(), raise_server_exceptions=False) as client:
        yield client


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_every_admin_route_is_503_when_postgres_is_unreachable(
    http: TestClient, method: str, path: str, body: dict[str, Any] | None
) -> None:
    response = http.request(method, path, headers=ADMIN, json=body)

    assert response.status_code == 503
    assert response.headers["retry-after"] == str(DB_RETRY_AFTER_S)
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"]["code"] == "overloaded"
    assert response.json()["error"]["message"] == DB_UNAVAILABLE


def test_the_outage_is_logged_by_error_class_only(http: TestClient) -> None:
    with structlog.testing.capture_logs() as logs:
        http.get("/admin/tenants", headers=ADMIN)

    (event,) = [e for e in logs if e["event"] == "admin_db_unavailable"]
    assert set(event) == {"event", "log_level", "error_class"}
    assert event["error_class"]
