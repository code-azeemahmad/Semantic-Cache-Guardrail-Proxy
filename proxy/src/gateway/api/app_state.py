"""Shared objects the app factory puts on `app.state` (built in the lifespan, or injected)."""

from fastapi import Request

from gateway.cache.exact import ExactCache
from gateway.config import Settings
from gateway.db.request_row import RequestFacts
from gateway.guardrails.runner import GuardRunner
from gateway.pipeline.l2 import SemanticLookup
from gateway.providers.base import ModelProvider
from gateway.providers.concurrency import AdmissionLimiter
from gateway.providers.router import ModelRouter, breaker_config
from gateway.ratelimit.gate import RateLimitGate


def facts(request: Request) -> RequestFacts:
    """This request's log facts (set by the request-ID middleware). Without the middleware
    (a bare test app) a throwaway collector, so the pipeline never branches on it."""
    existing = getattr(request.state, "facts", None)
    if isinstance(existing, RequestFacts):
        return existing
    created = RequestFacts()
    request.state.facts = created
    return created


def settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("app settings missing: build the app with create_app()")
    return settings


def router(request: Request) -> ModelRouter:
    """The model router (one breaker per model), built on first use from the provider."""
    existing = getattr(request.app.state, "router", None)
    if isinstance(existing, ModelRouter):
        return existing
    built = ModelRouter(provider(request), breaker_config(settings(request)))
    request.app.state.router = built
    return built


def limiter(request: Request) -> AdmissionLimiter:
    """The admission limiter, built on first use from the settings."""
    existing = getattr(request.app.state, "limiter", None)
    if isinstance(existing, AdmissionLimiter):
        return existing
    config = settings(request)
    built = AdmissionLimiter(config.max_inflight, config.max_queue, config.queue_timeout_s)
    request.app.state.limiter = built
    return built


def provider(request: Request) -> ModelProvider:
    provider = getattr(request.app.state, "provider", None)
    if not isinstance(provider, ModelProvider):
        raise RuntimeError("model provider missing: the app lifespan has not started")
    return provider


def rate_gate(request: Request) -> RateLimitGate:
    gate = getattr(request.app.state, "rate_gate", None)
    if not isinstance(gate, RateLimitGate):
        raise RuntimeError("rate limiter missing: the app lifespan has not started")
    return gate


def guards(request: Request) -> GuardRunner:
    guards = getattr(request.app.state, "guards", None)
    if guards is None:
        raise RuntimeError("guard runner missing: the app lifespan has not started")
    return guards  # type: ignore[no-any-return]


def exact_cache(request: Request) -> ExactCache | None:
    """The L1 store, or None when the app runs without Redis (L1 is skipped)."""
    cache = getattr(request.app.state, "exact_cache", None)
    return cache if isinstance(cache, ExactCache) else None


def semantic(request: Request) -> SemanticLookup | None:
    """The L2 step, or None when the app runs without Qdrant (L2 is skipped)."""
    lookup = getattr(request.app.state, "semantic", None)
    return lookup if isinstance(lookup, SemanticLookup) else None
