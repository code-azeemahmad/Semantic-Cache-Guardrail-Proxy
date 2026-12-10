from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import gateway.main as main
from gateway.api.errors import UpstreamError
from gateway.config import Settings
from gateway.main import (
    CONNECT_TIMEOUT_S,
    MAX_UPSTREAM_CONNECTIONS,
    build_http_client,
    create_app,
    get_http_client,
)


def make_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def test_healthz_returns_200_ok() -> None:
    with TestClient(create_app(make_settings())) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unknown_route_is_404() -> None:
    with TestClient(create_app(make_settings())) as client:
        assert client.get("/nope").status_code == 404


def test_http_client_uses_design_timeouts_and_base_url() -> None:
    settings = make_settings(ollama_base_url="http://ollama.test:11434", total_timeout_s=90)

    client = build_http_client(settings)

    assert client.timeout.connect == CONNECT_TIMEOUT_S == 2.0
    assert client.timeout.read == 90
    assert str(client.base_url) == "http://ollama.test:11434"


def test_http_client_pool_is_limited_to_twenty(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    real_client = httpx.AsyncClient

    def spy(**kwargs: Any) -> httpx.AsyncClient:
        seen.update(kwargs)
        return real_client(**kwargs)

    monkeypatch.setattr(main.httpx, "AsyncClient", spy)

    build_http_client(make_settings())

    assert MAX_UPSTREAM_CONNECTIONS == 20
    assert seen["limits"].max_connections == 20


def test_lifespan_creates_one_shared_client_and_closes_it() -> None:
    app = create_app(make_settings())

    with TestClient(app):
        client = app.state.http_client
        assert isinstance(client, httpx.AsyncClient)
        assert not client.is_closed

    assert client.is_closed


def test_get_http_client_returns_the_shared_client() -> None:
    app = create_app(make_settings())
    seen: list[httpx.AsyncClient] = []

    @app.get("/probe")
    async def probe(request: Request) -> dict[str, bool]:
        seen.append(get_http_client(request))
        return {"ok": True}

    with TestClient(app) as client:
        client.get("/probe")
        client.get("/probe")

    assert len(seen) == 2
    assert seen[0] is seen[1] is app.state.http_client


def test_get_http_client_fails_clearly_outside_lifespan() -> None:
    app = FastAPI()
    request = Request({"type": "http", "app": app, "headers": []})

    with pytest.raises(RuntimeError, match="lifespan"):
        get_http_client(request)


def test_create_app_keeps_the_given_settings() -> None:
    settings = make_settings(primary_model="custom-model")

    app = create_app(settings)

    assert app.state.settings is settings


def test_create_app_installs_the_openai_error_handlers() -> None:
    app = create_app(make_settings())

    @app.get("/probe-error")
    async def probe_error() -> None:
        raise UpstreamError("upstream sent garbage")

    with TestClient(app) as client:
        response = client.get("/probe-error")

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"


def test_debug_mode_is_off_so_tracebacks_never_reach_clients() -> None:
    assert create_app(make_settings()).debug is False
