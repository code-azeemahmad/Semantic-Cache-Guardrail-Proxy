"""FastAPI app factory and lifespan.

The lifespan owns the process-wide clients (docs/coding-standards.md section 4): the shared
httpx.AsyncClient for Ollama, the Redis client and the Postgres engine (key lookup); Qdrant
joins in Phase 5. Startup fails closed without API_KEY_PEPPER or DATABASE_URL.
"""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from redis.asyncio import Redis
from sqlalchemy.exc import ArgumentError

from gateway.api.admin import router as admin_router
from gateway.api.chat import router as v1_router
from gateway.api.errors import install_error_handlers
from gateway.api.request_id import RequestIdMiddleware
from gateway.auth.key_cache import RedisKeyCache
from gateway.auth.key_directory import PostgresKeyDirectory
from gateway.auth.lookup import Authenticator
from gateway.auth.tenant_store import PostgresTenantDirectory, RedisTenantCache
from gateway.config import Settings, get_settings
from gateway.db.session import build_engine, build_sessionmaker
from gateway.logs import configure_logging
from gateway.providers.base import ModelProvider
from gateway.providers.ollama import OllamaProvider

CONNECT_TIMEOUT_S = 2.0  # docs/design.md section 7: connect 2 s, read 120 s, pool 20
MAX_UPSTREAM_CONNECTIONS = 20
REDIS_TIMEOUT_S = 0.5  # a slow Redis must not stall auth; FM-2 falls back to Postgres


class StartupConfigError(RuntimeError):
    """A required setting is missing; the message names the variable, never its value."""


def build_http_client(settings: Settings) -> httpx.AsyncClient:
    """Create the shared upstream client; the read timeout follows TOTAL_TIMEOUT_S."""
    return httpx.AsyncClient(
        base_url=settings.ollama_base_url,
        timeout=httpx.Timeout(settings.total_timeout_s, connect=CONNECT_TIMEOUT_S),
        limits=httpx.Limits(max_connections=MAX_UPSTREAM_CONNECTIONS),
    )


def build_redis_client(settings: Settings) -> Redis:
    return Redis.from_url(
        settings.redis_url.get_secret_value(),
        decode_responses=True,
        socket_timeout=REDIS_TIMEOUT_S,
        socket_connect_timeout=REDIS_TIMEOUT_S,
    )


def required_secrets(settings: Settings) -> tuple[str, str]:
    """(pepper, database URL); fails closed if either is unset."""
    if settings.api_key_pepper is None:
        raise StartupConfigError("API_KEY_PEPPER is not set")
    if settings.database_url is None:
        raise StartupConfigError("DATABASE_URL is not set")
    return settings.api_key_pepper.get_secret_value(), settings.database_url.get_secret_value()


def get_http_client(request: Request) -> httpx.AsyncClient:
    """Return the shared client; fails loudly if the lifespan did not run."""
    client = getattr(request.app.state, "http_client", None)
    if not isinstance(client, httpx.AsyncClient):
        raise RuntimeError("shared http client missing: the app lifespan has not started")
    return client


def create_app(
    settings: Settings | None = None,
    provider: ModelProvider | None = None,
    authenticator: Authenticator | None = None,
) -> FastAPI:
    """Build the app; `provider` and `authenticator` replace the real ones (tests, fakes)."""
    resolved = settings if settings is not None else get_settings()
    configure_logging(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            if authenticator is None:
                pepper, database_url = required_secrets(resolved)
                try:
                    redis = build_redis_client(resolved)
                except ValueError:  # its text can hold URL parts, e.g. a password
                    raise StartupConfigError("REDIS_URL is invalid") from None
                stack.push_async_callback(redis.aclose)
                try:
                    engine = build_engine(database_url)
                except (ArgumentError, ValueError):
                    raise StartupConfigError("DATABASE_URL is invalid") from None
                stack.push_async_callback(engine.dispose)
                app.state.redis = redis
                app.state.sessions = build_sessionmaker(engine)
                app.state.authenticator = Authenticator(
                    pepper=pepper,
                    cache=RedisKeyCache(redis),
                    directory=PostgresKeyDirectory(app.state.sessions),
                    tenant_cache=RedisTenantCache(redis),
                    tenant_directory=PostgresTenantDirectory(app.state.sessions),
                )
            app.state.http_client = build_http_client(resolved)
            stack.push_async_callback(app.state.http_client.aclose)
            if provider is None:
                app.state.provider = OllamaProvider(app.state.http_client)
            yield

    app = FastAPI(title="Semantic Cache & Guardrail Proxy", lifespan=lifespan)
    app.state.settings = resolved
    if provider is not None:
        app.state.provider = provider  # injected providers need no lifespan (tests, fakes)
    if authenticator is not None:
        app.state.authenticator = authenticator
    install_error_handlers(app)
    app.add_middleware(RequestIdMiddleware)  # added last = outermost: even a 500 gets an ID
    app.include_router(v1_router)
    app.include_router(admin_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
