"""T1.2a: every error message is written by the gateway (PII audit of T1.2).

Fixed defaults per error class, guardrail messages from a category enum, validation
messages from a table keyed by pydantic's error type (never pydantic's own text, never the
input), field paths limited to schema names and indexes, and framework 404/405 errors in
the OpenAI shape.
"""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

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
    validation_message,
)
from gateway.api.schemas import ChatCompletionRequest

PII = "jane@example.com"
VALID: dict[str, Any] = {"model": "default", "messages": [{"role": "user", "content": PII}]}


def client() -> TestClient:
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/chat")
    async def chat(request: ChatCompletionRequest) -> dict[str, str]:
        return {"model": request.model}

    return TestClient(app, raise_server_exceptions=False)


def message_for(body: Any) -> str:
    response = client().post("/chat", json=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    text: str = response.json()["error"]["message"]
    assert PII not in response.text
    return text


# ---------- fixed defaults ----------


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (GatewayError(), "internal error"),
        (InvalidRequestError(), "invalid request"),
        (PromptTooLongError(), "prompt is too long"),
        (ModelNotAllowedError(), "model is not allowed; use 'default' or one listed by /v1/models"),
        (AuthenticationError(), "invalid or missing API key"),
        (TenantSuspendedError(), "tenant is suspended"),
        (RequestTooLargeError(), "request body is too large"),
        (RateLimitedError(retry_after_s=1), "rate limit exceeded"),
        (BudgetExceededError(retry_after_s=1), "token budget exceeded"),
        (UpstreamError(), "model server returned an invalid response"),
        (OverloadedError(retry_after_s=1), "server is busy"),
        (UpstreamUnavailableError(retry_after_s=1), "model server unavailable"),
        (UpstreamTimeoutError(), "model server timed out"),
    ],
)
def test_every_error_class_has_a_fixed_default_message(error: GatewayError, message: str) -> None:
    assert error.message == message


@pytest.mark.parametrize(
    ("category", "message"),
    [
        (GuardrailCategory.PII, "request blocked by guardrail: pii"),
        (GuardrailCategory.PROMPT_INJECTION, "request blocked by guardrail: prompt_injection"),
        (GuardrailCategory.BANNED_PATTERN, "request blocked by guardrail: banned_pattern"),
    ],
)
def test_guardrail_messages_come_only_from_the_category(
    category: GuardrailCategory, message: str
) -> None:
    error = GuardrailBlockedError(category)

    assert error.message == message
    assert (error.status_code, error.code) == (403, "blocked_by_guardrail")


def test_guardrail_error_refuses_free_text() -> None:
    with pytest.raises(TypeError):
        GuardrailBlockedError(f"matched {PII}")  # type: ignore[arg-type]


# ---------- validation messages ----------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"messages": []}, "messages: must not be empty"),
        ({"model": ""}, "model: must not be empty"),
        ({"temperature": 5}, "temperature: is out of range"),
        ({"max_tokens": 0}, "max_tokens: is out of range"),
        ({"temperature": PII}, "temperature: has the wrong type"),
        ({"stream": PII}, "stream: has the wrong type"),
        ({"cache": PII}, "cache: has an unsupported value"),
        (
            {"messages": [{"role": "tool", "content": PII}]},
            "messages.0.role: has an unsupported value",
        ),
        ({"messages": [{"role": "user"}]}, "messages.0.content: is required"),
        (
            {"stop": ["a", "b", "c", "d", "e"]},
            "stop: must be a string or a list of at most 4 strings",
        ),
        ({"stop": 3}, "stop: must be a string or a list of at most 4 strings"),
        ({"stop": [PII, 3]}, "stop: must be a string or a list of at most 4 strings"),
        ({"tools": [{"type": "function"}]}, "field 'tools' is not supported"),
        ({"n": 2}, "n > 1 is not supported"),
        (
            {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
            "messages.0.content: non-text message content (e.g. images) is not supported",
        ),
    ],
)
def test_validation_messages_are_fixed_per_error_type(
    overrides: dict[str, Any], expected: str
) -> None:
    assert message_for({**VALID, **overrides}) == expected


def test_missing_required_field() -> None:
    assert message_for({"messages": VALID["messages"]}) == "model: is required"


def test_body_that_is_not_an_object() -> None:
    assert message_for([PII]) == "request body must be a JSON object"


def test_malformed_json_message() -> None:
    response = client().post(
        "/chat",
        content=f'{{"model": "{PII}"'.encode(),
        headers={"content-type": "application/json"},
    )

    assert response.json()["error"]["message"] == "request body is not valid JSON"
    assert PII not in response.text


def test_location_keeps_only_schema_names_and_indexes() -> None:
    error = RequestValidationError(
        [{"type": "missing", "loc": ("body", "response_format", PII, 0), "msg": "x", "input": None}]
    )

    assert validation_message(error) == "response_format: is required"


def test_unknown_error_type_and_unlisted_value_error_text_are_not_echoed() -> None:
    unknown = RequestValidationError(
        [{"type": "brand_new_type", "loc": ("body", "seed"), "msg": PII, "input": PII}]
    )
    value_error = RequestValidationError(
        [
            {
                "type": "value_error",
                "loc": ("body",),
                "msg": f"Value error, {PII}",
                "input": PII,
                "ctx": {"error": ValueError(PII)},
            }
        ]
    )

    assert validation_message(unknown) == "seed: is invalid"
    assert validation_message(value_error) == "invalid request"


# ---------- framework errors ----------


def test_unknown_route_is_openai_shaped_404() -> None:
    response = client().get(f"/v1/{PII}")

    assert response.status_code == 404
    assert response.json()["error"] == {
        "message": "not found",
        "type": "invalid_request_error",
        "code": "not_found",
        "request_id": None,
    }
    assert PII not in response.text


def test_wrong_method_is_openai_shaped_405_with_allow_header() -> None:
    response = client().get("/chat")

    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"
    assert response.json()["error"]["message"] == "method not allowed"
    assert response.headers["allow"] == "POST"


@pytest.mark.parametrize(
    ("status", "expected_status", "code"),
    [
        (401, 401, "invalid_api_key"),
        (409, 400, "invalid_request"),
        (413, 413, "request_too_large"),
        (499, 400, "invalid_request"),
        (503, 500, "internal_error"),
    ],
)
def test_other_http_exceptions_map_to_documented_errors_never_the_detail(
    status: int, expected_status: int, code: str
) -> None:
    from starlette.exceptions import HTTPException

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/raise")
    async def raise_it() -> None:
        raise HTTPException(
            status_code=status,
            detail=f"user {PII} exists",
            headers={"X-Leak": PII, "Content-Type": "text/plain", "WWW-Authenticate": "Bearer"},
        )

    response = TestClient(app, raise_server_exceptions=False).get("/raise")

    assert response.status_code == expected_status
    assert response.json()["error"]["code"] == code
    assert PII not in response.text and "x-leak" not in response.headers
    assert response.headers["content-type"] == "application/json"
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "body",
    [
        {**VALID, "messages": PII},
        {**VALID, "messages": [{"role": "user", "content": {PII: PII}}]},
        {**VALID, "n": PII},
        PII,
    ],
)
def test_odd_bodies_never_echo_input(body: Any) -> None:
    message_for(body)


def test_text_plain_body_is_rejected_without_echo() -> None:
    response = client().post("/chat", content=PII.encode(), headers={"content-type": "text/plain"})

    assert response.status_code == 400 and PII not in response.text


def test_empty_validation_error_list() -> None:
    assert validation_message(RequestValidationError([])) == "invalid request"
