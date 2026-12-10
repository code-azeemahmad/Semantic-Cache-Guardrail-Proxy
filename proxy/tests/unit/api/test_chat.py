from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openai import AsyncOpenAI

from gateway.api.chat import router
from gateway.config import Settings
from gateway.main import create_app
from tests.fakes.auth import AUTH_HEADERS, TEST_KEY, make_authenticator
from tests.fakes.ratelimit import make_rate_gate


def client(**overrides: Any) -> TestClient:
    base = {"primary_model": "primary-x", "fallback_model": "fallback-y"}
    base.update(overrides)
    return TestClient(
        headers=AUTH_HEADERS,
        app=create_app(
            Settings(_env_file=None, **base),
            authenticator=make_authenticator(),
            rate_gate=make_rate_gate(),
        ),
    )  # type: ignore[call-arg]


def test_list_models_has_openai_list_shape() -> None:
    with client() as http:
        response = http.get("/v1/models")

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    assert [m["id"] for m in body["data"]] == ["default", "primary-x"]
    for model in body["data"]:
        assert model["object"] == "model"
        assert isinstance(model["created"], int)
        assert model["owned_by"] == "gateway"


def test_list_models_never_exposes_the_fallback() -> None:
    with client() as http:
        ids = [m["id"] for m in http.get("/v1/models").json()["data"]]

    assert "fallback-y" not in ids


async def test_openai_sdk_parses_the_model_list() -> None:
    app = create_app(
        Settings(_env_file=None, primary_model="primary-x"),
        authenticator=make_authenticator(),
        rate_gate=make_rate_gate(),
    )  # type: ignore[call-arg]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gw", headers=AUTH_HEADERS
    ) as http:
        sdk = AsyncOpenAI(base_url="http://gw/v1", api_key=TEST_KEY, http_client=http)

        page = await sdk.models.list()

    assert [model.id for model in page.data] == ["default", "primary-x"]


def test_models_route_fails_clearly_without_create_app_settings() -> None:
    app = FastAPI()
    app.include_router(router)

    response = TestClient(headers=AUTH_HEADERS, app=app, raise_server_exceptions=False).get(
        "/v1/models"
    )

    assert response.status_code == 500
