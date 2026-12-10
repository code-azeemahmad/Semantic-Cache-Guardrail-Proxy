"""/v1 authentication through the app: 401/503 shapes, SDK contract, logs (docs/api.md)."""

import io
import json
from typing import Any

import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from gateway.config import Settings
from gateway.logs import configure_logging
from gateway.main import create_app
from gateway.providers.base import ChatResult, Usage
from tests.fakes.auth import (
    AUTH_HEADERS,
    TEST_KEY,
    TEST_KEY_ID,
    TEST_TENANT_ID,
    InMemoryKeyCache,
    InMemoryKeyDirectory,
    make_authenticator,
)
from tests.fakes.ratelimit import make_rate_gate
from tests.unit.api.fake_provider import FakeProvider, chunk, usage_chunk

BODY = {"model": "default", "messages": [{"role": "user", "content": "hi"}]}


def app_client(
    cache: InMemoryKeyCache | None = None, directory: InMemoryKeyDirectory | None = None
) -> TestClient:
    settings = Settings(_env_file=None, primary_model="primary-x")  # type: ignore[call-arg]
    provider = FakeProvider(
        script=[chunk("ok", finish="stop"), usage_chunk()],
        result=ChatResult("x", "primary-x", "ok", "stop", Usage(1, 1)),
    )
    app = create_app(
        settings,
        provider=provider,
        authenticator=make_authenticator(cache, directory),
        rate_gate=make_rate_gate(),
    )
    return TestClient(app)


@pytest.mark.parametrize(
    ("method", "path", "json"),
    [("GET", "/v1/models", None), ("POST", "/v1/chat/completions", BODY)],
)
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer sk-nope"}, {"Authorization": f"Token {TEST_KEY}"}],
)
def test_v1_routes_need_a_valid_key(
    method: str, path: str, json: Any, headers: dict[str, str]
) -> None:
    with app_client() as client:
        response = client.request(method, path, json=json, headers=headers)

    assert response.status_code == 401
    error = response.json()["error"]
    assert (error["type"], error["code"]) == ("authentication_error", "invalid_api_key")
    assert error["request_id"] == response.headers["x-request-id"]
    assert TEST_KEY not in response.text


def test_tenant_fields_in_body_and_headers_are_ignored() -> None:
    """Tenant-ID spoofing (docs/security.md section 3): only the key decides the tenant."""
    other = "11111111-1111-4111-8111-111111111111"
    client = app_client()
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    with client:
        response = client.post(
            "/v1/chat/completions",
            json={**BODY, "tenant_id": other, "user": other},
            headers={**AUTH_HEADERS, "X-Tenant-Id": other},
        )
    logs = [json.loads(line) for line in stream.getvalue().splitlines()]

    assert response.status_code == 200
    tenants = {e["tenant_id"] for e in logs if "tenant_id" in e}
    assert tenants == {str(TEST_TENANT_ID)}


def test_healthz_needs_no_key() -> None:
    with app_client() as client:
        assert client.get("/healthz").status_code == 200


def test_valid_key_reaches_the_route() -> None:
    with app_client() as client:
        response = client.post("/v1/chat/completions", json=BODY, headers=AUTH_HEADERS)
    assert response.status_code == 200


def test_auth_is_checked_before_body_validation() -> None:
    with app_client() as client:
        response = client.post("/v1/chat/completions", json={"model": 1})
    assert response.status_code == 401


def test_two_authorization_headers_are_rejected() -> None:
    with app_client() as client:
        response = client.get(
            "/v1/models",
            headers=[("Authorization", f"Bearer {TEST_KEY}"), ("Authorization", "Bearer x")],
        )
    assert response.status_code == 401


def test_stores_down_is_503_with_retry_after() -> None:
    cache, directory = InMemoryKeyCache(down=True), InMemoryKeyDirectory(down=True)
    with app_client(cache, directory) as client:
        response = client.get("/v1/models", headers=AUTH_HEADERS)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "overloaded"
    assert int(response.headers["retry-after"]) > 0


async def test_openai_sdk_raises_authentication_error_on_401() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    app = create_app(settings, authenticator=make_authenticator(), rate_gate=make_rate_gate())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw"
    ) as http:
        sdk = openai.AsyncOpenAI(
            base_url="http://gw/v1", api_key="sk-wrong", http_client=http, max_retries=0
        )
        with pytest.raises(openai.AuthenticationError):
            await sdk.models.list()


def test_logs_name_the_tenant_on_success_and_never_the_key() -> None:
    client = app_client()  # create_app configures logging; point it at a buffer afterwards
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    with client:
        client.post("/v1/chat/completions", json=BODY, headers=AUTH_HEADERS)
        client.get("/v1/models", headers={"Authorization": "Bearer sk-nope"})
    logs = [json.loads(line) for line in stream.getvalue().splitlines()]

    assert TEST_KEY not in stream.getvalue()
    assert [e["outcome"] for e in logs if e["event"] == "auth_rejected"] == ["malformed"]
    completed = [e for e in logs if e["event"] == "request_completed"]
    assert completed[0]["tenant_id"] == str(TEST_TENANT_ID)
    assert completed[0]["key_id"] == str(TEST_KEY_ID)
    assert "tenant_id" not in completed[1] and "key_id" not in completed[1]
