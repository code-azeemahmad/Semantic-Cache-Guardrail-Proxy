"""FastAPI app factory and lifespan.

The lifespan owns the process-wide clients (docs/coding-standards.md section 4): one shared
httpx.AsyncClient for Ollama now; Redis and Qdrant clients join it in later phases.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request

from gateway.api.chat import router as v1_router
from gateway.api.errors import install_error_handlers
from gateway.api.request_id import RequestIdMiddleware
from gateway.config import Settings, get_settings
from gateway.logs import configure_logging
from gateway.providers.base import ModelProvider
from gateway.providers.ollama import OllamaProvider

CONNECT_TIMEOUT_S = 2.0  # docs/design.md section 7: connect 2 s, read 120 s, pool 20
MAX_UPSTREAM_CONNECTIONS = 20


def build_http_client(settings: Settings) -> httpx.AsyncClient:
    """Create the shared upstream client; the read timeout follows TOTAL_TIMEOUT_S."""
    return httpx.AsyncClient(
        base_url=settings.ollama_base_url,
        timeout=httpx.Timeout(settings.total_timeout_s, connect=CONNECT_TIMEOUT_S),
        limits=httpx.Limits(max_connections=MAX_UPSTREAM_CONNECTIONS),
    )


def get_http_client(request: Request) -> httpx.AsyncClient:
    """Return the shared client; fails loudly if the lifespan did not run."""
    client = getattr(request.app.state, "http_client", None)
    if not isinstance(client, httpx.AsyncClient):
        raise RuntimeError("shared http client missing: the app lifespan has not started")
    return client


def create_app(settings: Settings | None = None, provider: ModelProvider | None = None) -> FastAPI:
    """Build the app; `provider` replaces the Ollama provider (tests, fakes)."""
    resolved = settings if settings is not None else get_settings()
    configure_logging(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.http_client = build_http_client(resolved)
        if provider is None:
            app.state.provider = OllamaProvider(app.state.http_client)
        try:
            yield
        finally:
            await app.state.http_client.aclose()

    app = FastAPI(title="Semantic Cache & Guardrail Proxy", lifespan=lifespan)
    app.state.settings = resolved
    if provider is not None:
        app.state.provider = provider  # injected providers need no lifespan (tests, fakes)
    install_error_handlers(app)
    app.add_middleware(RequestIdMiddleware)  # added last = outermost: even a 500 gets an ID
    app.include_router(v1_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
