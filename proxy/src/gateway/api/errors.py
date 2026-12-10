"""The single GatewayError hierarchy and its OpenAI-shaped handlers (docs/api.md section 4).

Messages are written by the gateway, never copied from client input, so they cannot leak
prompts or PII. Unexpected exceptions are caught by `CatchAllMiddleware` so that neither the
client nor the server log (uvicorn prints tracebacks with `str(exc)`) ever sees their text.
"""

from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = structlog.get_logger(__name__)


class GatewayError(Exception):
    status_code = 500
    error_type = "api_error"
    code = "internal_error"
    requires_retry_after = False

    def __init__(self, message: str, *, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        if self.requires_retry_after and (retry_after_s is None or retry_after_s <= 0):
            raise ValueError(f"{type(self).__name__} needs a positive retry_after_s")
        self.message = message
        self.retry_after_s = retry_after_s


class InvalidRequestError(GatewayError):
    status_code, error_type, code = 400, "invalid_request_error", "invalid_request"


class PromptTooLongError(InvalidRequestError):
    code = "prompt_too_long"


class ModelNotAllowedError(InvalidRequestError):
    code = "model_not_allowed"


class AuthenticationError(GatewayError):
    status_code, error_type, code = 401, "authentication_error", "invalid_api_key"


class GuardrailBlockedError(GatewayError):
    status_code, error_type, code = 403, "permission_error", "blocked_by_guardrail"


class TenantSuspendedError(GuardrailBlockedError):
    code = "tenant_suspended"


class RequestTooLargeError(GatewayError):
    status_code, error_type, code = 413, "invalid_request_error", "request_too_large"


class RateLimitedError(GatewayError):
    status_code, error_type, code = 429, "rate_limit_error", "rate_limited"
    requires_retry_after = True


class BudgetExceededError(RateLimitedError):
    code = "budget_exceeded"


class UpstreamError(GatewayError):
    status_code, code = 502, "upstream_error"


class OverloadedError(GatewayError):
    status_code, code = 503, "overloaded"
    requires_retry_after = True


class UpstreamUnavailableError(OverloadedError):
    code = "upstream_unavailable"


class UpstreamTimeoutError(GatewayError):
    status_code, code = 504, "upstream_timeout"


def _request_id(request: Request) -> str | None:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) else None


def error_body(error: GatewayError, request_id: str | None) -> dict[str, Any]:
    """OpenAI error object; also used for the final SSE event after a stream started."""
    return {
        "error": {
            "message": error.message,
            "type": error.error_type,
            "code": error.code,
            "request_id": request_id,
        }
    }


def error_response(request: Request, error: GatewayError) -> JSONResponse:
    body = error_body(error, _request_id(request))
    headers = {"Retry-After": str(error.retry_after_s)} if error.retry_after_s else None
    return JSONResponse(status_code=error.status_code, content=body, headers=headers)


def _validation_message(exc: RequestValidationError) -> str:
    """Location and reason of the first problem; never the offending input value."""
    first = exc.errors()[0] if exc.errors() else {}
    location = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
    reason = str(first.get("msg", "invalid request"))
    return f"{location}: {reason}" if location else reason


async def _handle_gateway_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, GatewayError):  # registered for GatewayError only
        raise exc
    return error_response(request, exc)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):  # registered for it only
        raise exc
    # Never log `exc` or `str(exc)`: RequestValidationError renders the offending input values.
    return error_response(request, InvalidRequestError(_validation_message(exc)))


class CatchAllMiddleware:
    """Turn any unhandled exception into a 500 and log only its class name.

    Starlette's own server-error handler always re-raises, after which uvicorn logs the full
    traceback and message; this middleware sits inside it, so nothing escapes the app.
    Never log `exc` itself or `str(exc)`: exception text can carry prompts or answers.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = finished = False

        async def tracking_send(message: Message) -> None:
            nonlocal started, finished
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                finished = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            request = Request(scope)
            logger.error(
                "unhandled_exception",
                error_class=type(exc).__name__,
                request_id=_request_id(request),
                response_started=started,
            )
            if not started:
                response = error_response(request, GatewayError("internal error"))
                await response(scope, receive, send)
            elif not finished:  # headers are out: the status cannot change, so end the body
                await send({"type": "http.response.body", "body": b"", "more_body": False})


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(GatewayError, _handle_gateway_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_middleware(CatchAllMiddleware)
