"""The single GatewayError hierarchy and its OpenAI-shaped handlers (docs/api.md section 4).

Messages are written by the gateway, never copied from client input, so they cannot leak
prompts or PII. Clients never see stack traces.
"""

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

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


def error_response(request: Request, error: GatewayError) -> JSONResponse:
    body = {
        "error": {
            "message": error.message,
            "type": error.error_type,
            "code": error.code,
            "request_id": _request_id(request),
        }
    }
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
    return error_response(request, InvalidRequestError(_validation_message(exc)))


async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    logger.error(
        "unhandled_exception", error_class=type(exc).__name__, request_id=_request_id(request)
    )
    return error_response(request, GatewayError("internal error"))


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(GatewayError, _handle_gateway_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected)
