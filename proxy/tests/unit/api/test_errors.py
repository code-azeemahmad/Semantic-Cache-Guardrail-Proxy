from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from gateway.api.errors import (
    AuthenticationError,
    BudgetExceededError,
    GatewayError,
    GuardrailBlockedError,
    GuardrailCategory,
    InvalidRequestError,
    ModelNotAllowedError,
    OverloadedError,
    PromptTooLongError,
    RateLimitedError,
    RequestTooLargeError,
    TenantSuspendedError,
    UpstreamError,
    UpstreamTimeoutError,
    UpstreamUnavailableError,
    install_error_handlers,
)
from gateway.api.schemas import ChatCompletionRequest

PII_PROMPT = "my card is 4111 1111 1111 1111"


def app_raising(error: Exception) -> TestClient:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise error

    @app.post("/chat")
    async def chat(request: ChatCompletionRequest) -> dict[str, str]:
        return {"model": request.model}

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("error", "status", "error_type", "code"),
    [
        (InvalidRequestError("bad"), 400, "invalid_request_error", "invalid_request"),
        (PromptTooLongError("long"), 400, "invalid_request_error", "prompt_too_long"),
        (ModelNotAllowedError("nope"), 400, "invalid_request_error", "model_not_allowed"),
        (AuthenticationError("who"), 401, "authentication_error", "invalid_api_key"),
        (
            GuardrailBlockedError(GuardrailCategory.PII),
            403,
            "permission_error",
            "blocked_by_guardrail",
        ),
        (TenantSuspendedError("off"), 403, "permission_error", "tenant_suspended"),
        (RequestTooLargeError("big"), 413, "invalid_request_error", "request_too_large"),
        (UpstreamError("bad json"), 502, "api_error", "upstream_error"),
        (UpstreamTimeoutError("slow"), 504, "api_error", "upstream_timeout"),
    ],
)
def test_each_error_maps_to_documented_status_and_openai_shape(
    error: GatewayError, status: int, error_type: str, code: str
) -> None:
    response = app_raising(error).get("/boom")

    assert response.status_code == status
    payload = response.json()["error"]
    assert payload["type"] == error_type
    assert payload["code"] == code
    assert payload["message"] == error.message
    assert "request_id" in payload
    assert "retry-after" not in response.headers


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (RateLimitedError("slow down", retry_after_s=3), 429, "rate_limited"),
        (BudgetExceededError("budget", retry_after_s=3600), 429, "budget_exceeded"),
        (OverloadedError("queue full", retry_after_s=2), 503, "overloaded"),
        (UpstreamUnavailableError("down", retry_after_s=30), 503, "upstream_unavailable"),
    ],
)
def test_capacity_and_policy_rejections_carry_retry_after(
    error: GatewayError, status: int, code: str
) -> None:
    response = app_raising(error).get("/boom")

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert response.headers["retry-after"] == str(error.retry_after_s)


def test_retry_after_must_be_positive() -> None:
    with pytest.raises(ValueError, match="retry_after_s"):
        RateLimitedError("x", retry_after_s=0)


def test_request_id_from_request_state_is_echoed() -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.middleware("http")
    async def set_request_id(request: Any, call_next: Any) -> Any:
        request.state.request_id = "req-123"
        return await call_next(request)

    @app.get("/boom")
    async def boom() -> None:
        raise UpstreamError("x")

    response = TestClient(app).get("/boom")

    assert response.json()["error"]["request_id"] == "req-123"


def test_body_validation_failure_is_400_invalid_request_not_422() -> None:
    response = app_raising(RuntimeError()).post(
        "/chat", json={"model": "default", "messages": [], "temperature": 9}
    )

    assert response.status_code == 400
    payload = response.json()["error"]
    assert payload["code"] == "invalid_request"
    assert payload["type"] == "invalid_request_error"


def test_validation_message_never_echoes_the_prompt() -> None:
    response = app_raising(RuntimeError()).post(
        "/chat",
        json={"model": "default", "messages": [{"role": "tool", "content": PII_PROMPT}]},
    )

    assert response.status_code == 400
    assert "4111" not in response.text


def test_malformed_json_is_400_invalid_request() -> None:
    response = app_raising(RuntimeError()).post(
        "/chat", content=b"{not json", headers={"content-type": "application/json"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_unexpected_exception_is_500_without_stack_trace() -> None:
    response = app_raising(RuntimeError("secret internals")).get("/boom")

    assert response.status_code == 500
    payload = response.json()["error"]
    assert payload["code"] == "internal_error"
    assert "secret internals" not in response.text
    assert "Traceback" not in response.text


PII_MARKER = "jane@example.com 555-12-3456"


def raw_asgi_app_raising(error: Exception) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise error

    return app


async def test_unexpected_exception_never_reaches_the_server_log() -> None:
    # Raw ASGI (not TestClient): an exception escaping the app is what uvicorn logs
    # with a full traceback, so nothing may escape.
    app = raw_asgi_app_raising(RuntimeError(f"failed on {PII_MARKER}"))
    transport = httpx.ASGITransport(app=app)

    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            response = await client.get("/boom")

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert PII_MARKER not in response.text
    assert logs == [
        {
            "event": "unhandled_exception",
            "log_level": "error",
            "error_class": "RuntimeError",
            "request_id": None,
            "response_started": False,
        }
    ]


async def test_exception_after_stream_started_is_contained_and_logged_by_class_only() -> None:
    app = FastAPI()
    install_error_handlers(app)

    async def chunks() -> AsyncIterator[bytes]:
        yield b"data: first\n\n"
        raise ValueError(f"mid-stream {PII_MARKER}")

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        return StreamingResponse(chunks(), media_type="text/event-stream")

    transport = httpx.ASGITransport(app=app)
    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            response = await client.get("/stream")

    assert response.status_code == 200  # headers were already sent
    assert PII_MARKER not in response.text
    assert logs[0]["error_class"] == "ValueError"
    assert logs[0]["response_started"] is True
    assert all(PII_MARKER not in str(entry) for entry in logs)
