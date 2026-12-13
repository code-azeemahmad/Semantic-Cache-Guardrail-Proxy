"""FastAPI app factory and lifespan.

The lifespan owns the process-wide clients (docs/coding-standards.md section 4): the shared
httpx.AsyncClient for Ollama, the Redis client, the Postgres engine (key lookup) and the
Qdrant client (L2). Startup fails closed without API_KEY_PEPPER or DATABASE_URL; Qdrant down
or a collection of another shape only leaves L2 off (ADR-015).
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
import structlog
from fastapi import FastAPI, Request
from redis.asyncio import Redis
from sqlalchemy.exc import ArgumentError

from gateway.api.admin import router as admin_router
from gateway.api.admin_log import router as admin_log_router
from gateway.api.body_limit import BodyLimitMiddleware
from gateway.api.chat import chat_router as v1_chat_router
from gateway.api.chat import router as v1_router
from gateway.api.errors import install_error_handlers
from gateway.api.health import router as health_router
from gateway.api.metrics import router as metrics_router
from gateway.api.request_id import RequestIdMiddleware
from gateway.auth.key_cache import RedisKeyCache
from gateway.auth.key_directory import PostgresKeyDirectory
from gateway.auth.lookup import Authenticator
from gateway.auth.tenant_store import PostgresTenantDirectory, RedisTenantCache
from gateway.cache.entities import EntityExtractorError, shared_entity_extractor
from gateway.cache.exact import ExactCache
from gateway.cache.semantic import SemanticCache
from gateway.cache.verifier import Verifier
from gateway.config import Settings, get_settings
from gateway.db.log_writer import RequestLogWriter, postgres_sink
from gateway.db.session import build_engine, build_sessionmaker
from gateway.guardrails.pii import PiiDetectorError, shared_pii_detector
from gateway.guardrails.runner import GuardRunner
from gateway.logs import configure_logging
from gateway.metrics import prom
from gateway.pipeline.l2 import SemanticLookup
from gateway.providers.base import ModelProvider
from gateway.providers.breaker import BreakerState
from gateway.providers.concurrency import AdmissionLimiter
from gateway.providers.embeddings import OllamaEmbedder
from gateway.providers.ollama import OllamaProvider
from gateway.providers.router import ModelRouter
from gateway.ratelimit.degraded import InMemoryRateLimiter
from gateway.ratelimit.gate import RateLimitGate
from gateway.ratelimit.limiter import LimiterUnavailableError, RedisRateLimiter

CONNECT_TIMEOUT_S = 2.0  # docs/design.md section 7: connect 2 s, read 120 s, pool 20
MAX_UPSTREAM_CONNECTIONS = 20
REDIS_TIMEOUT_S = 0.5  # a slow Redis must not stall auth; FM-2 falls back to Postgres


logger = structlog.get_logger(__name__)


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


async def build_rate_gate(redis: "Redis") -> RateLimitGate:
    """Redis limiter (script preloaded) with the in-memory fallback. A Redis outage at
    startup is not fatal: the gate starts degraded and recovers on its own (ADR-006)."""
    limiter = RedisRateLimiter(redis)
    try:
        await limiter.load()
    except LimiterUnavailableError:
        logger.warning("ratelimit_script_load_failed")
    return RateLimitGate(limiter, InMemoryRateLimiter())


async def build_guards(settings: Settings) -> GuardRunner:
    """Load the spaCy model once per process (seconds; off the event loop) and fail startup if
    it is missing: strict PII modes could not answer anything without it."""
    try:
        detector = await asyncio.to_thread(shared_pii_detector, settings.spacy_model)
    except PiiDetectorError:
        raise StartupConfigError("SPACY_MODEL is not installed or failed to load") from None
    return GuardRunner(
        detector,
        timeout_s=settings.guard_timeout_ms / 1000,
        max_queued=settings.pii_queue_max,
    )


async def build_semantic(
    settings: Settings,
    http_client: httpx.AsyncClient,
    provider: ModelProvider,
    stack: AsyncExitStack,
    model_busy: Callable[[], bool] = lambda: False,
) -> SemanticLookup:
    """The L2 step: Qdrant client, embedder, NER (a second, NER-only copy of SPACY_MODEL,
    loaded once per process, off the event loop) and the verifier on the provider itself
    (never the breaker). Its closers go on `stack`. Not started: the lifespan calls `start()`."""
    try:
        entities = await asyncio.to_thread(shared_entity_extractor, settings.spacy_model)
    except EntityExtractorError:
        raise StartupConfigError("SPACY_MODEL is not installed or failed to load") from None
    timeout_s = settings.l2_timeout_ms / 1000
    cache = SemanticCache.from_url(settings.qdrant_url, settings.embed_dim)
    stack.push_async_callback(cache.close)
    lookup = SemanticLookup(
        cache,
        OllamaEmbedder(http_client, settings.embed_model, settings.embed_dim, timeout_s),
        entities,
        Verifier(provider, settings.verifier_model),
        timeout_s=timeout_s,
        embedding_model=settings.embed_model,
        model_busy=model_busy,
    )
    stack.push_async_callback(lookup.close)  # first out: cancels a pending retry
    return lookup


def model_busy(app: FastAPI, primary: str) -> bool:
    """True while requests wait for a model slot, or while the primary's breaker is not
    closed (traffic is then on the fallback, which is also VERIFIER_MODEL): the L2 verifier
    stands aside (FM-7, ADR-015). The limiter and router are built on first use."""
    limiter = getattr(app.state, "limiter", None)
    if isinstance(limiter, AdmissionLimiter) and limiter.waiting > 0:
        return True
    router = getattr(app.state, "router", None)
    return isinstance(router, ModelRouter) and router.state(primary) is not BreakerState.CLOSED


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
    rate_gate: RateLimitGate | None = None,
    guards: GuardRunner | None = None,
    exact_cache: ExactCache | None = None,
    semantic: SemanticLookup | None = None,
    log_writer: RequestLogWriter | None = None,
) -> FastAPI:
    """Build the app; `provider`, `authenticator`, `rate_gate` and `guards` replace the real
    ones (tests, fakes). Without an injected authenticator the lifespan builds Redis, Postgres,
    the authenticator and (unless injected) the rate gate. Unless injected, the lifespan builds
    the guard runner on the process-wide PII detector (loaded once, then shared). The L1
    cache uses the lifespan's Redis; with an injected authenticator it is off unless
    `exact_cache` is given. L2 likewise: built with the real stores, or `semantic` injected;
    the lifespan starts it either way. The request-log writer is built on the Postgres
    sessions (or `log_writer` injected), started in the lifespan and flushed before the
    engine is disposed; without either there is no request log."""
    resolved = settings if settings is not None else get_settings()
    configure_logging(resolved)
    prom.set_models(resolved.primary_model, resolved.fallback_model)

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
                if log_writer is None:
                    app.state.log_writer = RequestLogWriter(postgres_sink(app.state.sessions))
                app.state.authenticator = Authenticator(
                    pepper=pepper,
                    cache=RedisKeyCache(redis),
                    directory=PostgresKeyDirectory(app.state.sessions),
                    tenant_cache=RedisTenantCache(redis),
                    tenant_directory=PostgresTenantDirectory(app.state.sessions),
                )
                if rate_gate is None:
                    app.state.rate_gate = await build_rate_gate(redis)
                if exact_cache is None:
                    app.state.exact_cache = ExactCache(redis)
            writer = getattr(app.state, "log_writer", None)
            if isinstance(writer, RequestLogWriter):
                writer.start()
                stack.push_async_callback(writer.close)  # LIFO: flushed before engine.dispose
            app.state.http_client = build_http_client(resolved)
            stack.push_async_callback(app.state.http_client.aclose)
            if provider is None:
                app.state.provider = OllamaProvider(
                    app.state.http_client, resolved.ttft_timeout_s, resolved.total_timeout_s
                )
            if guards is None:
                app.state.guards = await build_guards(resolved)
            if authenticator is None and semantic is None:
                app.state.semantic = await build_semantic(
                    resolved,
                    app.state.http_client,
                    app.state.provider,
                    stack,
                    model_busy=lambda: model_busy(app, resolved.primary_model),
                )
            l2 = getattr(app.state, "semantic", None)
            if isinstance(l2, SemanticLookup):
                if semantic is not None:
                    stack.push_async_callback(l2.close)
                await l2.start()  # never raises: L2 stays off and retries later
            yield

    app = FastAPI(title="Semantic Cache & Guardrail Proxy", lifespan=lifespan)
    app.state.settings = resolved
    if provider is not None:
        app.state.provider = provider  # injected providers need no lifespan (tests, fakes)
    if authenticator is not None:
        app.state.authenticator = authenticator
    if rate_gate is not None:
        app.state.rate_gate = rate_gate
    if guards is not None:
        app.state.guards = guards
    if exact_cache is not None:
        app.state.exact_cache = exact_cache
    if semantic is not None:
        app.state.semantic = semantic
    if log_writer is not None:
        app.state.log_writer = log_writer
    install_error_handlers(app)
    app.add_middleware(BodyLimitMiddleware)  # 413 over MAX_BODY_BYTES, via the error handler
    app.add_middleware(RequestIdMiddleware)  # added last = outermost: even a 500 gets an ID
    app.include_router(v1_router)
    app.include_router(v1_chat_router)
    app.include_router(admin_router)
    app.include_router(admin_log_router)
    app.include_router(health_router)
    app.include_router(metrics_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
