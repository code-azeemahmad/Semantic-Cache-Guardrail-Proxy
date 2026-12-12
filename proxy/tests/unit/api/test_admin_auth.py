"""Admin token check (docs/security.md section 2): constant-time, fail closed, fixed 401."""

import io
from typing import Any

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

import gateway.api.admin as admin
import gateway.api.bearer as bearer
from gateway.config import Settings
from gateway.logs import configure_logging
from gateway.main import create_app
from tests.fakes.auth import TEST_ADMIN_TOKEN as ADMIN_TOKEN
from tests.fakes.auth import TEST_KEY, make_authenticator
from tests.fakes.ratelimit import make_rate_gate


def client(admin_token: str | None = ADMIN_TOKEN) -> TestClient:
    settings = Settings(_env_file=None, admin_token=admin_token)  # type: ignore[call-arg]
    app = create_app(settings, authenticator=make_authenticator(), rate_gate=make_rate_gate())

    @app.get("/admin-probe", dependencies=[Depends(admin.require_admin)])
    async def probe() -> dict[str, str]:
        return {"ok": "yes"}

    return TestClient(app)


def test_correct_token_passes() -> None:
    with client() as http:
        response = http.get("/admin-probe", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert response.json() == {"ok": "yes"}


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": f"bearer {ADMIN_TOKEN}"},
        {"Authorization": f"Bearer {ADMIN_TOKEN}x"},
        {"Authorization": f"Bearer {ADMIN_TOKEN[:-1]}"},
        {"Authorization": ADMIN_TOKEN},
        {"Authorization": f"Bearer {TEST_KEY}"},  # a client key is not an admin token
    ],
)
def test_wrong_or_missing_token_is_401(headers: dict[str, str]) -> None:
    with client() as http:
        response = http.get("/admin-probe", headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_two_authorization_headers_are_401() -> None:
    with client() as http:
        response = http.get(
            "/admin-probe",
            headers=[("Authorization", f"Bearer {ADMIN_TOKEN}"), ("Authorization", "Bearer x")],
        )
    assert response.status_code == 401


def test_no_admin_token_configured_means_admin_is_closed() -> None:
    with client(admin_token=None) as http:
        response = http.get("/admin-probe", headers={"Authorization": "Bearer "})
    assert response.status_code == 401


def test_every_admin_route_requires_the_token() -> None:
    with client() as http:
        for route in admin.router.routes:
            path = route.path.replace("{tenant_id}", "x").replace("{key_id}", "x")  # type: ignore[attr-defined]
            for method in route.methods:  # type: ignore[attr-defined]
                assert http.request(method, path).status_code == 401, (method, path)


def test_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = bearer.hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(bearer.hmac, "compare_digest", spy)
    with client() as http:
        http.get("/admin-probe", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        http.get("/admin-probe", headers={"Authorization": "nonsense"})
    assert len(calls) == 2  # compared even when the header shape is wrong


def test_token_never_logged() -> None:
    http = client()
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    with http:
        http.get("/admin-probe", headers={"Authorization": f"Bearer {ADMIN_TOKEN}x"})
    assert ADMIN_TOKEN not in stream.getvalue()
    assert "admin_rejected" in stream.getvalue()
