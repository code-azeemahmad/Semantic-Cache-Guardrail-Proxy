import json
from typing import Any

import httpx
import pytest
import structlog
from fastapi.testclient import TestClient
from openai import AsyncOpenAI

import gateway.api.upstream as upstream_module
from gateway.config import Settings
from gateway.main import create_app
from gateway.providers.base import (
    ChatResult,
    ProviderConnectionError,
    ProviderHTTPError,
    ProviderProtocolError,
    ProviderStreamError,
    ProviderTimeoutError,
    Usage,
)
from tests.fakes.auth import AUTH_HEADERS, TEST_KEY, make_authenticator
from tests.fakes.guards import make_guards
from tests.fakes.ratelimit import make_rate_gate
from tests.unit.api.fake_provider import HAPPY, FakeProvider, Sleep, chunk, usage_chunk
from tests.unit.api.log_helpers import events_of

PROMPT = "What is semantic caching?"


def settings() -> Settings:
    return Settings(_env_file=None, primary_model="primary-x", fallback_model="fallback-y")  # type: ignore[call-arg]


def body(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"model": "default", "messages": [{"role": "user", "content": PROMPT}]}
    base.update(overrides)
    return base


def events(text: str) -> list[str]:
    return [block for block in text.split("\n\n") if block]


def data_events(text: str) -> list[Any]:
    out: list[Any] = []
    for block in events(text):
        if block.startswith("data: "):
            payload = block[len("data: ") :]
            out.append(payload if payload == "[DONE]" else json.loads(payload))
    return out


def post(provider: FakeProvider, **overrides: Any) -> httpx.Response:
    with TestClient(
        headers=AUTH_HEADERS,
        app=create_app(
            settings(),
            provider=provider,
            authenticator=make_authenticator(),
            rate_gate=make_rate_gate(),
        ),
    ) as client:
        return client.post("/v1/chat/completions", json=body(**overrides))


def post_capturing_logs(
    provider: FakeProvider, **overrides: Any
) -> tuple[httpx.Response, list[dict[str, Any]]]:
    """Build the app first: create_app reconfigures structlog, which would undo capture_logs."""
    with TestClient(
        headers=AUTH_HEADERS,
        app=create_app(
            settings(),
            provider=provider,
            authenticator=make_authenticator(),
            rate_gate=make_rate_gate(),
        ),
    ) as client:
        with structlog.testing.capture_logs() as logs:
            response = client.post("/v1/chat/completions", json=body(**overrides))
    return response, logs


# ---------- non-streaming ----------


def test_non_stream_returns_openai_chat_completion() -> None:
    provider = FakeProvider(
        result=ChatResult("chatcmpl-up", "upstream-model", "Hello", "stop", Usage(9, 2))
    )

    response = post(provider)

    assert response.status_code == 200
    data = response.json()
    assert data["object"] == "chat.completion"
    assert data["id"].startswith("chatcmpl-")
    assert data["id"] != "chatcmpl-up"
    assert data["model"] == "primary-x"
    assert data["choices"] == [
        {"index": 0, "message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}
    ]
    assert data["usage"] == {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11}
    assert response.headers["x-model-used"] == "primary-x"
    assert provider.calls == [("chat", "primary-x")]


def test_non_stream_without_usage_omits_it() -> None:
    provider = FakeProvider(result=ChatResult("x", "m", "Hi", "length", None))

    assert "usage" not in post(provider).json()


def test_unknown_model_is_rejected_before_calling_upstream() -> None:
    provider = FakeProvider()

    response = post(provider, model="gpt-4o")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "model_not_allowed"
    assert provider.calls == []


def test_unsupported_feature_is_400() -> None:
    response = post(FakeProvider(), tools=[{"type": "function"}])

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


# ---------- streaming ----------


def test_stream_relays_chunks_with_one_restamped_id_and_model() -> None:
    response = post(FakeProvider(), stream=True)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["x-model-used"] == "primary-x"
    items = data_events(response.text)
    assert items[-1] == "[DONE]"
    chunks = items[:-1]
    assert [c["choices"][0]["delta"].get("content") for c in chunks] == ["Hel", "lo"]
    assert len({c["id"] for c in chunks}) == 1
    assert chunks[0]["id"].startswith("chatcmpl-") and chunks[0]["id"] != "chatcmpl-upstream"
    assert {c["model"] for c in chunks} == {"primary-x"}


def test_usage_chunk_only_when_client_asks_for_it() -> None:
    without = data_events(post(FakeProvider(), stream=True).text)
    with_usage = data_events(
        post(FakeProvider(), stream=True, stream_options={"include_usage": True}).text
    )

    assert not any(isinstance(c, dict) and "usage" in c for c in without)
    assert with_usage[-2]["usage"]["total_tokens"] == 11


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (ProviderConnectionError("x"), 503, "upstream_unavailable"),
        (ProviderTimeoutError("x"), 504, "upstream_timeout"),
        (ProviderHTTPError(500), 502, "upstream_error"),
        (ProviderHTTPError(404), 502, "upstream_error"),
        (ProviderHTTPError(503), 503, "overloaded"),
        (ProviderProtocolError("x"), 502, "upstream_error"),
        (ProviderStreamError("x"), 502, "upstream_error"),
    ],
)
@pytest.mark.parametrize("stream", [True, False])
def test_errors_before_the_first_chunk_are_real_http_errors(
    error: Exception, status: int, code: str, stream: bool
) -> None:
    provider = FakeProvider(script=[error], result=error)

    response = post(provider, stream=stream)

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    if status in (429, 503):
        assert int(response.headers["retry-after"]) > 0


def test_error_after_first_chunk_becomes_final_error_event() -> None:
    provider = FakeProvider(script=[chunk("Hel"), ProviderStreamError("x")])

    response = post(provider, stream=True)

    assert response.status_code == 200
    items = data_events(response.text)
    assert items[0]["choices"][0]["delta"]["content"] == "Hel"
    assert items[-1]["error"]["code"] == "upstream_error"
    assert items[-1]["error"]["request_id"] == response.headers["x-request-id"]
    assert "[DONE]" not in items


def test_keep_alive_comments_while_waiting_for_first_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(upstream_module, "KEEPALIVE_INTERVAL_S", 0.05)
    provider = FakeProvider(script=[Sleep(0.3), *HAPPY])

    response = post(provider, stream=True)

    blocks = events(response.text)
    assert blocks[0] == ": keep-alive"
    first_data = next(i for i, b in enumerate(blocks) if b.startswith("data: "))
    assert all(b == ": keep-alive" for b in blocks[:first_data])
    assert data_events(response.text)[-1] == "[DONE]"


def test_slow_first_chunk_then_error_is_an_error_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upstream_module, "KEEPALIVE_INTERVAL_S", 0.05)
    provider = FakeProvider(script=[Sleep(0.2), ProviderTimeoutError("x")])

    response = post(provider, stream=True)

    assert response.status_code == 200
    assert data_events(response.text)[-1]["error"]["code"] == "upstream_timeout"


def test_empty_upstream_stream_still_ends_with_done() -> None:
    response = post(FakeProvider(script=[]), stream=True)

    assert data_events(response.text) == ["[DONE]"]


# ---------- OpenAI SDK contract ----------


async def test_openai_sdk_streams_and_completes_through_the_gateway() -> None:
    provider = FakeProvider(
        script=[chunk("Hel"), chunk("lo", finish="stop"), usage_chunk()],
        result=ChatResult("x", "m", "Hello", "stop", Usage(9, 2)),
    )
    app = create_app(
        settings(),
        provider=provider,
        authenticator=make_authenticator(),
        rate_gate=make_rate_gate(),
        guards=make_guards(),  # ASGITransport skips the lifespan
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gw", headers=AUTH_HEADERS
    ) as http:
        sdk = AsyncOpenAI(base_url="http://gw/v1", api_key=TEST_KEY, http_client=http)
        messages: Any = [{"role": "user", "content": PROMPT}]

        completion = await sdk.chat.completions.create(model="default", messages=messages)
        stream = await sdk.chat.completions.create(
            model="default", messages=messages, stream=True, stream_options={"include_usage": True}
        )
        parts = [c async for c in stream]

    assert completion.choices[0].message.content == "Hello"
    assert "".join(c.choices[0].delta.content or "" for c in parts if c.choices) == "Hello"
    assert parts[-1].usage is not None and parts[-1].usage.total_tokens == 11


def test_stream_bug_before_first_chunk_is_a_500_not_an_upstream_error() -> None:
    with TestClient(
        headers=AUTH_HEADERS,
        app=create_app(
            settings(),
            provider=FakeProvider(script=[ValueError(PROMPT)]),
            authenticator=make_authenticator(),
            rate_gate=make_rate_gate(),
        ),
        raise_server_exceptions=False,
    ) as client:
        response = client.post("/v1/chat/completions", json=body(stream=True))

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert PROMPT not in response.text


async def test_missing_provider_is_a_500() -> None:
    transport = httpx.ASGITransport(
        app=create_app(settings(), authenticator=make_authenticator(), rate_gate=make_rate_gate())
    )  # lifespan never runs
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gw", headers=AUTH_HEADERS
    ) as http:
        response = await http.post("/v1/chat/completions", json=body())

    assert response.status_code == 500


@pytest.mark.parametrize(
    "script",
    [
        list(HAPPY),
        [],
        [ProviderConnectionError("down")],
        [chunk("Hel"), ProviderStreamError("boom")],
        [Sleep(0.3), chunk("Hel"), chunk("lo", finish="stop")],
    ],
    ids=["happy", "empty", "error-before-start", "error-mid-stream", "keep-alive"],
)
def test_stream_always_closes_the_upstream_generator(
    monkeypatch: pytest.MonkeyPatch, script: list[Any]
) -> None:
    monkeypatch.setattr(upstream_module, "KEEPALIVE_INTERVAL_S", 0.05)
    provider = FakeProvider(script=script)

    post(provider, stream=True)

    assert provider.closed


def test_bug_mid_stream_ends_with_internal_error_event() -> None:
    provider = FakeProvider(script=[chunk("Hel"), ValueError(PROMPT)])
    response, logs = post_capturing_logs(provider, stream=True)

    parsed = data_events(response.text)
    assert response.status_code == 200
    assert parsed[-1]["error"]["code"] == "internal_error"
    assert parsed[-1]["error"]["request_id"] == response.headers["x-request-id"]
    assert "[DONE]" not in parsed
    assert events_of(logs) == ["stream_internal_error"]
    assert PROMPT not in response.text and PROMPT not in str(logs)
    assert provider.closed


def test_upstream_error_mid_stream_is_logged_by_class_only() -> None:
    provider = FakeProvider(script=[chunk("Hel"), ProviderStreamError(PROMPT)])
    _, logs = post_capturing_logs(provider, stream=True)

    events_logged = [entry for entry in logs if entry["event"] == "upstream_stream_error"]
    assert events_logged == [
        {
            "event": "upstream_stream_error",
            "error_class": "ProviderStreamError",
            "log_level": "warning",
        }
    ]
