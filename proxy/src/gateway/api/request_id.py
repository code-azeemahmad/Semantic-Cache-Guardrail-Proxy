"""Request-ID middleware: one UUID per request, on the response, in logs and error bodies.

The gateway always generates the request ID: clients reuse their own IDs on retries, and a
tenant could replay one seen for another tenant, while `requests.request_id` is unique.
A valid incoming `X-Request-Id` UUID is kept only as `client_request_id` (logs, request
state) for correlation; anything else is ignored, so no client text reaches logs/headers.

Also writes the access line, `request_completed` (method, route template, status,
duration up to the last response byte). It replaces uvicorn's access log, which carries the
client IP and the raw query string; the route template keeps client-chosen path text out of
the logs too.
"""

import time
import uuid

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gateway.metrics import prom

HEADER = b"x-request-id"
UNMATCHED_ROUTE = "unmatched"
KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
OTHER_METHOD = "OTHER"  # the method is a client-chosen token
MS_PER_S = 1000
METERED_ROUTES = frozenset({"/v1/chat/completions"})  # requests_total, request_latency_seconds

# Bound during a request (auth: tenant and key; orchestrator: cache outcome).
REQUEST_LOG_FIELDS = ("tenant_id", "key_id", "cache_status")
logger = structlog.get_logger(__name__)


def _incoming_id(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name.lower() == HEADER:
            try:
                return str(uuid.UUID(value.decode("latin-1")))
            except ValueError:
                return None
    return None


def _method(scope: Scope) -> str:
    method = scope.get("method")
    return method if method in KNOWN_METHODS else OTHER_METHOD


def _record_metrics(scope: Scope, status: int | None, seconds: float) -> None:
    """Chat requests only. Tenant from the authenticated principal, cache status as the
    orchestrator set it; both absent when the request ended before those steps."""
    if _route_template(scope) not in METERED_ROUTES:
        return
    state = scope.get("state", {})
    principal = state.get("principal")
    cache_status = state.get("cache_status")
    prom.record_request(
        tenant=getattr(principal, "tenant_id", None),
        status=status,
        cache=cache_status if isinstance(cache_status, str) else None,
        seconds=seconds,
    )


def _route_template(scope: Scope) -> str:
    """The matched route's template (e.g. `/v1/chat/completions`), never the raw path."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else UNMATCHED_ROUTE


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = str(uuid.uuid4())
        client_request_id = _incoming_id(scope)
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["client_request_id"] = client_request_id
        context = {"request_id": request_id}
        if client_request_id is not None:
            context["client_request_id"] = client_request_id

        status: int | None = None
        started = time.perf_counter()
        # When the last body byte went out: work after it (background tasks, the cache write
        # in a stream's finish hook) is not the client's wait and must not skew latency.
        ended: float | None = None

        async def send_with_id(message: Message) -> None:
            nonlocal status, ended
            if message["type"] == "http.response.start":
                status = message["status"]
                kept = [(k, v) for k, v in message.get("headers", []) if k.lower() != HEADER]
                message = {**message, "headers": [*kept, (HEADER, request_id.encode())]}
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                ended = time.perf_counter()

        with structlog.contextvars.bound_contextvars(**context):
            try:
                await self.app(scope, receive, send_with_id)
            finally:
                duration_s = (ended or time.perf_counter()) - started
                logger.info(
                    "request_completed",
                    method=_method(scope),
                    path=_route_template(scope),
                    status=status,
                    duration_ms=round(duration_s * MS_PER_S, 1),
                )
                # Bound by auth and the orchestrator; never let them outlive this request's context.
                structlog.contextvars.unbind_contextvars(*REQUEST_LOG_FIELDS)
                try:
                    _record_metrics(scope, status, duration_s)
                except Exception as exc:  # metrics must never mask the request's own outcome
                    logger.error("metrics_record_failed", error_class=type(exc).__name__)
