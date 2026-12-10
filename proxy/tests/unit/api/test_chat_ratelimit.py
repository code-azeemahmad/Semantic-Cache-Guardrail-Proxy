"""Rate limit and budget on /v1/chat/completions (design steps 4 and 14): admitted before the
model is called, 429 with Retry-After otherwise, settled with real usage on every exit path."""

import io
import json
from typing import Any

import httpx
from fastapi.testclient import TestClient

from gateway.config import Settings
from gateway.logs import configure_logging
from gateway.main import create_app
from gateway.providers.base import (
    ChatResult,
    ProviderConnectionError,
    ProviderTimeoutError,
    Usage,
)
from gateway.ratelimit.limiter import Decision
from tests.fakes.auth import AUTH_HEADERS, TEST_TENANT_ID, make_authenticator
from tests.fakes.ratelimit import FAKE_REMAINING, RecordingLimiter, make_rate_gate
from tests.unit.api.fake_provider import FakeProvider, Sleep, chunk, usage_chunk

PROMPT = "a" * 40  # 10 estimated tokens


def settings() -> Settings:
    return Settings(_env_file=None, primary_model="primary-x", fallback_model="fallback-y")  # type: ignore[call-arg]


def post(provider: FakeProvider, limiter: RecordingLimiter, **overrides: Any) -> httpx.Response:
    body: dict[str, Any] = {
        "model": "default",
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": 50,
    }
    body.update(overrides)
    app = create_app(
        settings(),
        provider=provider,
        authenticator=make_authenticator(),
        rate_gate=make_rate_gate(limiter),
    )
    with TestClient(app, headers=AUTH_HEADERS) as client:
        return client.post("/v1/chat/completions", json=body)


REPORTED = Usage(30, 12)


def ok_result(usage: Usage | None = REPORTED) -> ChatResult:
    return ChatResult("chatcmpl-up", "upstream-model", "Hello", "stop", usage)


def test_admitted_request_reserves_prompt_estimate_plus_max_tokens() -> None:
    limiter = RecordingLimiter()
    response = post(FakeProvider(result=ok_result()), limiter)

    assert response.status_code == 200
    assert response.headers["x-ratelimit-remaining"] == str(FAKE_REMAINING)
    assert limiter.admitted == [(TEST_TENANT_ID, 10 + 50)]  # tenant from the key, not the body


def test_non_stream_settles_with_reported_usage() -> None:
    limiter = RecordingLimiter()
    post(FakeProvider(result=ok_result()), limiter)

    assert [actual for _, actual in limiter.settled] == [42]


def test_non_stream_without_usage_settles_an_estimate() -> None:
    limiter = RecordingLimiter()
    post(FakeProvider(result=ok_result(usage=None)), limiter)

    assert [actual for _, actual in limiter.settled] == [10 + 2]  # "Hello" = 2 tokens


def test_upstream_failure_refunds_the_reservation() -> None:
    limiter = RecordingLimiter()
    response = post(FakeProvider(result=ProviderConnectionError()), limiter)

    assert response.status_code == 503
    assert [actual for _, actual in limiter.settled] == [0]


def test_stream_settles_with_the_usage_chunk() -> None:
    limiter = RecordingLimiter()
    provider = FakeProvider(script=[chunk("Hel"), chunk("lo", finish="stop"), usage_chunk(30, 5)])
    response = post(provider, limiter, stream=True)

    assert response.status_code == 200 and response.headers["x-ratelimit-remaining"] == "7"
    assert [actual for _, actual in limiter.settled] == [35]


def test_stream_without_usage_settles_on_what_was_relayed() -> None:
    limiter = RecordingLimiter()
    provider = FakeProvider(script=[chunk("abcd"), chunk("efgh", finish="stop")])
    post(provider, limiter, stream=True)

    assert [actual for _, actual in limiter.settled] == [10 + 2]


def test_stream_failing_before_the_first_chunk_refunds() -> None:
    limiter = RecordingLimiter()
    response = post(FakeProvider(script=[ProviderConnectionError()]), limiter, stream=True)

    assert response.status_code == 503
    assert [actual for _, actual in limiter.settled] == [0]


def test_stream_failing_mid_way_charges_what_was_relayed() -> None:
    limiter = RecordingLimiter()
    provider = FakeProvider(script=[chunk("abcdefgh"), Sleep(0), ProviderConnectionError()])
    response = post(provider, limiter, stream=True)

    assert response.status_code == 200  # already started: error event in the stream
    assert [actual for _, actual in limiter.settled] == [10 + 2]


def test_rate_limited_is_429_with_retry_after_and_the_model_is_not_called() -> None:
    limiter = RecordingLimiter(reject=Decision(False, 0, 2500, "rate"))
    provider = FakeProvider(result=ok_result())
    response = post(provider, limiter)

    assert response.status_code == 429 and response.headers["retry-after"] == "3"
    assert response.json()["error"]["code"] == "rate_limited"
    assert provider.calls == [] and limiter.settled == []


def test_budget_exceeded_is_429_with_its_own_code() -> None:
    limiter = RecordingLimiter(reject=Decision(False, 4, 60_000, "budget"))
    response = post(FakeProvider(result=ok_result()), limiter)

    assert response.status_code == 429 and response.headers["retry-after"] == "60"
    assert response.json()["error"]["code"] == "budget_exceeded"


def test_invalid_requests_take_nothing_from_the_limits() -> None:
    limiter = RecordingLimiter()
    response = post(FakeProvider(result=ok_result()), limiter, model="not-a-model")

    assert response.status_code == 400 and limiter.admitted == []


def test_redis_down_serves_with_degraded_limits_and_no_settlement() -> None:
    limiter = RecordingLimiter(down=True)
    response = post(FakeProvider(result=ok_result()), limiter)

    assert response.status_code == 200 and limiter.settled == []


def test_bug_in_a_non_stream_call_refunds() -> None:
    limiter = RecordingLimiter()
    response = post(FakeProvider(result=RuntimeError("boom")), limiter)

    assert response.status_code == 500 and [a for _, a in limiter.settled] == [0]


def test_bug_before_the_first_stream_chunk_refunds() -> None:
    limiter = RecordingLimiter()
    response = post(FakeProvider(script=[RuntimeError("boom")]), limiter, stream=True)

    assert response.status_code == 500 and [a for _, a in limiter.settled] == [0]


def test_non_stream_timeout_charges_the_prompt_estimate() -> None:
    """The model worked until the timeout: not free, but the answer never came."""
    limiter = RecordingLimiter()
    response = post(FakeProvider(result=ProviderTimeoutError()), limiter)

    assert response.status_code == 504 and [a for _, a in limiter.settled] == [10]


def test_malformed_usage_falls_back_to_the_estimate() -> None:
    limiter = RecordingLimiter()
    response = post(FakeProvider(result=ok_result(usage=Usage(-5, 3))), limiter)

    assert response.status_code == 200 and [a for _, a in limiter.settled] == [10 + 2]


def test_any_settlement_failure_is_logged_by_class_only_and_the_answer_stands() -> None:
    limiter = RecordingLimiter(reconcile_error=RuntimeError("secret-detail"))
    stream = io.StringIO()
    configure_logging(settings(), stream=stream)
    app = create_app(
        settings(),
        provider=FakeProvider(result=ok_result()),
        authenticator=make_authenticator(),
        rate_gate=make_rate_gate(limiter),
    )
    configure_logging(settings(), stream=stream)  # create_app reconfigured logging
    with TestClient(app, headers=AUTH_HEADERS) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "default", "messages": [{"role": "user", "content": PROMPT}]},
        )

    assert response.status_code == 200
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    failed = [line for line in lines if line["event"] == "budget_reconcile_failed"]
    assert failed and failed[0]["error_class"] == "RuntimeError"
    assert "secret-detail" not in stream.getvalue()


def test_stream_settlement_failure_still_completes_the_stream() -> None:
    limiter = RecordingLimiter(reconcile_error=RuntimeError("secret-detail"))
    provider = FakeProvider(script=[chunk("Hel"), chunk("lo", finish="stop"), usage_chunk()])
    response = post(provider, limiter, stream=True)

    assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
    assert provider.closed
