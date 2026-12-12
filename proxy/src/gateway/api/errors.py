"""The single GatewayError hierarchy and its OpenAI-shaped handlers (docs/api.md section 4).

Messages are written by the gateway, never copied from client input, so they cannot leak
prompts or PII. Unexpected exceptions are caught by `CatchAllMiddleware` so that neither the
client nor the server log (uvicorn prints tracebacks with `str(exc)`) ever sees their text.
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gateway.api.admin_log_schemas import LOG_FIELD_NAMES, LOG_VALIDATOR_MESSAGES
from gateway.api.admin_schemas import ADMIN_FIELD_NAMES
from gateway.api.admin_schemas import VALIDATOR_MESSAGES as ADMIN_VALIDATOR_MESSAGES
from gateway.api.schemas import FIELD_NAMES as CHAT_FIELD_NAMES
from gateway.api.schemas import MAX_STOP_SEQUENCES
from gateway.api.schemas import VALIDATOR_MESSAGES as CHAT_VALIDATOR_MESSAGES

FIELD_NAMES = CHAT_FIELD_NAMES | ADMIN_FIELD_NAMES  # request bodies
QUERY_FIELD_NAMES = LOG_FIELD_NAMES  # query strings (admin request log)
VALIDATOR_MESSAGES = CHAT_VALIDATOR_MESSAGES | ADMIN_VALIDATOR_MESSAGES | LOG_VALIDATOR_MESSAGES

HTTP_SERVER_ERROR = 500
ADMIN_PATH_PREFIX = "/admin/"

logger = structlog.get_logger(__name__)


class GatewayError(Exception):
    """Base of every client-facing error. Each class has a fixed default message; a custom
    message must be gateway-written text, never client input or upstream text."""

    status_code = 500
    error_type = "api_error"
    code = "internal_error"
    default_message = "internal error"
    requires_retry_after = False

    def __init__(self, message: str | None = None, *, retry_after_s: int | None = None) -> None:
        resolved = message if message is not None else self.default_message
        super().__init__(resolved)
        if self.requires_retry_after and (retry_after_s is None or retry_after_s <= 0):
            raise ValueError(f"{type(self).__name__} needs a positive retry_after_s")
        self.message = resolved
        self.retry_after_s = retry_after_s


class InvalidRequestError(GatewayError):
    status_code, error_type, code = 400, "invalid_request_error", "invalid_request"
    default_message = "invalid request"


class PromptTooLongError(InvalidRequestError):
    code, default_message = "prompt_too_long", "prompt is too long"


class ModelNotAllowedError(InvalidRequestError):
    code = "model_not_allowed"
    default_message = "model is not allowed; use 'default' or one listed by /v1/models"


class NotFoundError(GatewayError):
    status_code, error_type, code = 404, "invalid_request_error", "not_found"
    default_message = "not found"


class MethodNotAllowedError(GatewayError):
    status_code, error_type, code = 405, "invalid_request_error", "method_not_allowed"
    default_message = "method not allowed"


class AuthenticationError(GatewayError):
    status_code, error_type, code = 401, "authentication_error", "invalid_api_key"
    default_message = "invalid or missing API key"


class GuardrailCategory(StrEnum):
    """What a guardrail block names; the matched text itself is never shown."""

    PII = "pii"
    PROMPT_INJECTION = "prompt_injection"
    BANNED_PATTERN = "banned_pattern"


class GuardrailBlockedError(GatewayError):
    status_code, error_type, code = 403, "permission_error", "blocked_by_guardrail"

    def __init__(self, category: GuardrailCategory) -> None:
        if not isinstance(category, GuardrailCategory):
            raise TypeError("GuardrailBlockedError takes a GuardrailCategory, not text")
        super().__init__(f"request blocked by guardrail: {category.value}")
        self.category = category


class TenantSuspendedError(GatewayError):
    status_code, error_type, code = 403, "permission_error", "tenant_suspended"
    default_message = "tenant is suspended"


class ConflictError(GatewayError):
    status_code, error_type, code = 409, "invalid_request_error", "conflict"
    default_message = "already exists"


class RequestTooLargeError(GatewayError):
    status_code, error_type, code = 413, "invalid_request_error", "request_too_large"
    default_message = "request body is too large"


class RateLimitedError(GatewayError):
    status_code, error_type, code = 429, "rate_limit_error", "rate_limited"
    default_message = "rate limit exceeded"
    requires_retry_after = True


class BudgetExceededError(RateLimitedError):
    code, default_message = "budget_exceeded", "token budget exceeded"


class UpstreamError(GatewayError):
    status_code, code = 502, "upstream_error"
    default_message = "model server returned an invalid response"


class OutputBlockedError(GatewayError):
    """Buffered output mode: the answer holds PII and the tenant's `pii_mode` is block. Fixed
    text: neither the answer nor what was found is ever echoed."""

    status_code, code = 502, "output_blocked"
    default_message = "response blocked by a guardrail"


class OverloadedError(GatewayError):
    status_code, code = 503, "overloaded"
    default_message = "server is busy"
    requires_retry_after = True


class UpstreamUnavailableError(OverloadedError):
    code, default_message = "upstream_unavailable", "model server unavailable"


class GuardrailUnavailableError(GatewayError):
    """A guard that a strict policy needs could not run (PII detection slow or failing, or a
    stored banned pattern that does not compile): fail closed (FM-10)."""

    status_code, code = 503, "guardrail_unavailable"
    default_message = "guardrails are temporarily unavailable"
    requires_retry_after = True


class UpstreamTimeoutError(GatewayError):
    status_code, code = 504, "upstream_timeout"
    default_message = "model server timed out"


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
    facts = getattr(request.state, "facts", None)
    if facts is not None:
        facts.error_code = error.code  # a fixed label, for the request log
    body = error_body(error, _request_id(request))
    headers = {"Retry-After": str(error.retry_after_s)} if error.retry_after_s else {}
    if request.url.path.startswith(ADMIN_PATH_PREFIX):
        headers["Cache-Control"] = "no-store"  # every admin response, errors too (api.md)
    return JSONResponse(status_code=error.status_code, content=body, headers=headers or None)


# Reason per pydantic error type; pydantic's own `msg` is never shown (it can quote input).
TYPE_REASONS = {
    "missing": "is required",
    "string_too_short": "must not be empty",
    "too_short": "must not be empty",
    "too_long": "has too many items",
    "greater_than": "is out of range",
    "greater_than_equal": "is out of range",
    "less_than": "is out of range",
    "less_than_equal": "is out of range",
    "literal_error": "has an unsupported value",
    "string_too_long": "is too long",
    "string_pattern_mismatch": "has an unsupported format",
    "timezone_aware": "must include a time zone",
    **dict.fromkeys(
        [
            "bool_parsing",
            "bool_type",
            "dict_type",
            "float_parsing",
            "float_type",
            "int_from_float",
            "int_parsing",
            "int_type",
            "list_type",
            "model_type",
            "model_attributes_type",
            "string_type",
        ],
        "has the wrong type",
    ),
}
NOT_AN_OBJECT = "request body must be a JSON object"
INVALID_JSON = "request body is not valid JSON"
STOP_MESSAGE = f"must be a string or a list of at most {MAX_STOP_SEQUENCES} strings"
UNKNOWN_REASON = "is invalid"
UNKNOWN_QUERY_PARAMETER = "request has an unsupported query parameter"
REQUEST_PARTS = ("body", "query")  # FastAPI's location prefix, not part of the field path


def validation_message(exc: RequestValidationError) -> str:
    """Field path and a fixed reason for the first problem; never input or pydantic text."""
    errors = exc.errors()
    if not errors:
        return InvalidRequestError.default_message
    first = errors[0]
    kind = str(first.get("type", ""))
    loc = tuple(first.get("loc", ()))
    path = [part for part in loc if part not in REQUEST_PARTS]
    if kind == "extra_forbidden" and loc[:1] == ("query",):
        return UNKNOWN_QUERY_PARAMETER  # never the parameter's name: it is client input
    if kind == "json_invalid":
        return INVALID_JSON
    if not path and kind in ("model_attributes_type", "model_type", "dict_type"):
        return NOT_AN_OBJECT
    names = QUERY_FIELD_NAMES if loc[:1] == ("query",) else FIELD_NAMES
    location = _location(path, names)
    if location == "stop":
        return f"stop: {STOP_MESSAGE}"
    reason = TYPE_REASONS.get(kind) or _validator_reason(first) or UNKNOWN_REASON
    if not location:
        return reason if reason in VALIDATOR_MESSAGES else InvalidRequestError.default_message
    return f"{location}: {reason}"


def _location(path: list[Any], names: frozenset[str]) -> str:
    """Schema field names and list indexes only, up to the first other part."""
    kept: list[str] = []
    for part in path:
        if isinstance(part, int) or part in names:
            kept.append(str(part))
        else:
            break
    return ".".join(kept)


def _validator_reason(error: Mapping[str, Any]) -> str | None:
    """One of our own validator messages, if this is one (never arbitrary ValueError text)."""
    if error.get("type") != "value_error":
        return None
    raised = (error.get("ctx") or {}).get("error")
    text = str(raised) if raised is not None else ""
    return text if text in VALIDATOR_MESSAGES else None


async def _handle_gateway_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, GatewayError):  # registered for GatewayError only
        raise exc
    return error_response(request, exc)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):  # registered for it only
        raise exc
    # Never log `exc` or `str(exc)`: RequestValidationError renders the offending input values.
    return error_response(request, InvalidRequestError(validation_message(exc)))


FRAMEWORK_ERRORS: dict[int, type[GatewayError]] = {
    401: AuthenticationError,
    404: NotFoundError,
    405: MethodNotAllowedError,
    413: RequestTooLargeError,
}
FORWARDED_HEADERS = frozenset({"allow", "www-authenticate", "retry-after"})


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    """Starlette/FastAPI HTTPExceptions as documented gateway errors (api.md section 4).

    The status alone picks the error class (other 4xx: 400 `invalid_request`, 5xx: 500
    `internal_error`); `exc.detail` is never shown, and only protocol headers such as
    `Allow` on a 405 are kept.
    """
    if not isinstance(exc, StarletteHTTPException):  # registered for it only
        raise exc
    error_class = FRAMEWORK_ERRORS.get(exc.status_code)
    if error_class is None:
        error_class = InvalidRequestError if exc.status_code < HTTP_SERVER_ERROR else GatewayError
    response = error_response(request, error_class())
    for name, value in (exc.headers or {}).items():
        if name.lower() in FORWARDED_HEADERS:
            response.headers[name] = value
    return response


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
                response = error_response(request, GatewayError())
                await response(scope, receive, send)
            elif not finished:  # headers are out: the status cannot change, so end the body
                await send({"type": "http.response.body", "body": b"", "more_body": False})


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(GatewayError, _handle_gateway_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_middleware(CatchAllMiddleware)
