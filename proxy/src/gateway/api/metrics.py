"""Prometheus exposition (docs/api.md section 3, T7.1). Never exposed publicly.

Requires `Authorization: Bearer <METRICS_TOKEN>`, compared in constant time (api/bearer.py);
with no METRICS_TOKEN configured every scrape is 401. Prometheus reads the token from a
Compose secret file, never from its config.

Gauges that describe current state (queue depth and capacity, breaker state per configured
model, rate limits in memory) are read from the app's limiter, router and rate gate at
scrape time, so the limiter and the pure breaker need no metric code and a breaker whose
cooldown ended shows half-open without a request.
"""

import structlog
from fastapi import APIRouter, Request, Response

from gateway.api import app_state
from gateway.api.bearer import bearer_matches
from gateway.api.errors import AuthenticationError
from gateway.metrics import prom
from gateway.providers.concurrency import AdmissionLimiter
from gateway.providers.router import ModelRouter
from gateway.ratelimit.gate import RateLimitGate

router = APIRouter()
logger = structlog.get_logger(__name__)


def _require_token(request: Request) -> None:
    expected = app_state.settings(request).metrics_token
    if expected is None:
        logger.warning("metrics_disabled")
        raise AuthenticationError()
    if not bearer_matches(request.headers.getlist("authorization"), expected):
        logger.info("metrics_rejected")
        raise AuthenticationError()


def _refresh_gauges(request: Request) -> None:
    state = request.app.state
    limiter = getattr(state, "limiter", None)
    if isinstance(limiter, AdmissionLimiter):
        prom.set_queue_depth(limiter.waiting)
        prom.set_queue_capacity(limiter.max_queue)
    else:
        prom.set_queue_depth(0)
    gate = getattr(state, "rate_gate", None)
    prom.set_ratelimit_degraded(isinstance(gate, RateLimitGate) and gate.degraded)
    model_router = getattr(state, "router", None)
    if isinstance(model_router, ModelRouter):
        settings = app_state.settings(request)
        for model in dict.fromkeys(
            m for m in (settings.primary_model, settings.fallback_model) if m
        ):
            prom.set_breaker_state(model, model_router.state(model))


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request) -> Response:
    _require_token(request)
    _refresh_gauges(request)
    body, content_type = prom.render()
    return Response(body, media_type=content_type)
