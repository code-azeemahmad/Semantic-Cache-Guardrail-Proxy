"""Prometheus exposition (docs/api.md section 3, T7.1). No auth; never exposed publicly.

Gauges that describe current state (queue depth and capacity, breaker state per configured
model, rate limits in memory) are read from the app's limiter, router and rate gate at
scrape time, so the limiter and the pure breaker need no metric code and a breaker whose
cooldown ended shows half-open without a request.
"""

from fastapi import APIRouter, Request, Response

from gateway.api import app_state
from gateway.metrics import prom
from gateway.providers.concurrency import AdmissionLimiter
from gateway.providers.router import ModelRouter
from gateway.ratelimit.gate import RateLimitGate

router = APIRouter()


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
    _refresh_gauges(request)
    body, content_type = prom.render()
    return Response(body, media_type=content_type)
