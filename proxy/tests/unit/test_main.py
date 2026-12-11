import asyncio
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import gateway.main as main
from gateway.api.errors import UpstreamError
from gateway.api.schemas import ChatCompletionRequest
from gateway.auth.lookup import Authenticator
from gateway.config import Settings
from gateway.main import (
    CONNECT_TIMEOUT_S,
    MAX_UPSTREAM_CONNECTIONS,
    build_http_client,
    create_app,
    get_http_client,
    model_busy,
)
from gateway.providers.base import ChatResult, ProviderTimeoutError
from gateway.providers.breaker import BreakerConfig
from gateway.providers.concurrency import AdmissionLimiter
from gateway.providers.models import ModelRoute
from gateway.providers.router import ModelRouter
from tests.fakes.auth import TEST_PEPPER


@pytest.mark.parametrize(
    ("missing", "variable"),
    [("api_key_pepper", "API_KEY_PEPPER"), ("database_url", "DATABASE_URL")],
)
def test_startup_fails_closed_without_auth_secrets(missing: str, variable: str) -> None:
    app = create_app(make_settings(**{missing: None}))

    with pytest.raises(main.StartupConfigError, match=f"^{variable} is not set$"):
        with TestClient(app):
            pass


@pytest.mark.parametrize(
    ("setting", "value", "variable"),
    [
        ("redis_url", "redis://:S3C#SENTINELPW@h:6379/0", "REDIS_URL"),
        ("database_url", "postgresql+asyncpg://u:SENTINELPW@h:notaport/db", "DATABASE_URL"),
    ],
)
def test_malformed_store_urls_fail_startup_with_fixed_text(
    setting: str, value: str, variable: str
) -> None:
    app = create_app(make_settings(**{setting: value}))

    with pytest.raises(main.StartupConfigError) as excinfo:
        with TestClient(app):
            pass
    assert str(excinfo.value) == f"{variable} is invalid"
    assert excinfo.value.__suppress_context__ and excinfo.value.__cause__ is None


def test_redis_url_is_a_secret() -> None:
    settings = make_settings(redis_url="redis://:SENTINELPW@h:6379/0")
    assert "SENTINELPW" not in repr(settings)


def test_lifespan_builds_the_real_authenticator_and_redis_timeouts() -> None:
    app = create_app(make_settings())

    with TestClient(app):
        assert isinstance(app.state.authenticator, Authenticator)


def test_redis_client_has_short_timeouts() -> None:
    redis = main.build_redis_client(make_settings())
    kwargs = redis.connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] == main.REDIS_TIMEOUT_S
    assert kwargs["socket_connect_timeout"] == main.REDIS_TIMEOUT_S
    assert kwargs["decode_responses"] is True


# The real lifespan builds Redis and Postgres clients lazily: no server is contacted here.
LIFESPAN_SECRETS: dict[str, Any] = {
    "api_key_pepper": TEST_PEPPER,
    "database_url": "postgresql+asyncpg://u:p@127.0.0.1:1/db",
}


def make_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**LIFESPAN_SECRETS, **overrides})  # type: ignore[call-arg]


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


# --- model_busy: when the L2 verifier stands aside (FM-7, ADR-015) --------------------------

PRIMARY = "primary-x"


class TimingOut:
    async def chat(self, request: ChatCompletionRequest, model: str) -> ChatResult:
        raise ProviderTimeoutError


def test_model_is_not_busy_before_the_limiter_and_router_exist() -> None:
    assert model_busy(FastAPI(), PRIMARY) is False


async def test_model_is_busy_while_a_request_waits_for_a_slot() -> None:
    app = FastAPI()
    limiter = AdmissionLimiter(max_inflight=1, max_queue=1, queue_timeout_s=5.0)
    app.state.limiter = limiter
    slot = await limiter.acquire()
    idle = model_busy(app, PRIMARY)

    waiter = asyncio.create_task(limiter.acquire())
    await asyncio.sleep(0)
    busy = model_busy(app, PRIMARY)
    slot.release()
    (await waiter).release()

    assert (idle, busy) == (False, True)
    assert model_busy(app, PRIMARY) is False


async def test_model_is_busy_while_the_primary_breaker_is_not_closed() -> None:
    app = FastAPI()
    router = ModelRouter(TimingOut(), BreakerConfig(), clock=lambda: 0.0)  # type: ignore[arg-type]
    app.state.router = router
    request = ChatCompletionRequest.model_validate(
        {"model": "default", "messages": [{"role": "user", "content": "hi"}]}
    )
    closed = model_busy(app, PRIMARY)

    for _ in range(3):  # 3 timeouts in a row open the breaker
        with pytest.raises(ProviderTimeoutError):
            await router.chat(request, ModelRoute(PRIMARY, PRIMARY, None))

    assert closed is False
    assert model_busy(app, PRIMARY) is True
