"""T6.2 through the endpoint: breaker, fallback model and the cache (docs/design.md section 6).

A fallback answer reports the fallback in `X-Model-Used` and the body, and is never cached.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

import fakeredis
import pytest
from fastapi.testclient import TestClient

import gateway.api.upstream as upstream_module
from gateway.api.schemas import ChatCompletionRequest
from gateway.guardrails.runner import GuardRunner
from gateway.providers.base import (
    ChatChunk,
    ChatResult,
    ProviderConnectionError,
    ProviderError,
    ProviderTimeoutError,
    Usage,
)
from gateway.providers.breaker import BreakerConfig
from gateway.providers.router import ModelRouter
from tests.fakes.auth import AUTH_HEADERS
from tests.fakes.guards import make_guards
from tests.unit.api.fake_provider import chunk, usage_chunk
from tests.unit.api.test_chat_cache import URL, body, build, exact_keys, stream_text

PRIMARY, FALLBACK = "primary-x", "fallback-y"


@dataclass
class Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


@dataclass
class PerModel:
    """Answers per model name; an entry in `errors` makes that model raise it."""

    errors: dict[str, ProviderError] = field(default_factory=dict)
    delays: dict[str, float] = field(default_factory=dict)  # sleep before answering or failing
    calls: list[str] = field(default_factory=list)

    async def stream_chat(
        self, request: ChatCompletionRequest, model: str
    ) -> AsyncIterator[ChatChunk]:
        self.calls.append(model)
        await asyncio.sleep(self.delays.get(model, 0))
        if model in self.errors:
            raise self.errors[model]
        yield chunk(f"from {model}", finish="stop")
        yield usage_chunk()

    async def chat(self, request: ChatCompletionRequest, model: str) -> ChatResult:
        self.calls.append(model)
        if model in self.errors:
            raise self.errors[model]
        return ChatResult("up", model, f"from {model}", "stop", Usage(9, 2))

    async def health_check(self) -> bool:
        return True


@pytest.fixture(scope="module")
def guards() -> GuardRunner:
    return make_guards()


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def provider() -> PerModel:
    return PerModel()


@pytest.fixture
def client(
    provider: PerModel, clock: Clock, server: fakeredis.FakeServer, guards: GuardRunner
) -> Iterator[TestClient]:
    app = build(provider, server, guards)  # type: ignore[arg-type]
    app.state.router = ModelRouter(provider, BreakerConfig(), clock)
    with TestClient(app, headers=AUTH_HEADERS) as test_client:
        yield test_client


def ask(client: TestClient, content: str = "What is the capital of France?", **extra: Any) -> Any:
    return client.post(URL, json=body(content, **extra))


class TestFallbackAnswer:
    def test_non_stream_reports_the_fallback_and_is_not_cached(
        self, client: TestClient, provider: PerModel, server: fakeredis.FakeServer
    ) -> None:
        provider.errors[PRIMARY] = ProviderConnectionError("down")
        for _ in range(2):  # the second request must not be a cache hit either
            response = ask(client)
            assert response.status_code == 200
            assert response.headers["X-Model-Used"] == FALLBACK
            assert response.headers["X-Cache"] == "MISS"
            assert response.json()["model"] == FALLBACK
            assert response.json()["choices"][0]["message"]["content"] == f"from {FALLBACK}"
        assert exact_keys(server) == []

    def test_stream_reports_the_fallback_and_is_not_cached(
        self, client: TestClient, provider: PerModel, server: fakeredis.FakeServer
    ) -> None:
        provider.errors[PRIMARY] = ProviderConnectionError("down")
        response = ask(client, stream=True)
        assert response.status_code == 200
        assert response.headers["X-Model-Used"] == FALLBACK
        assert stream_text(response.text) == f"from {FALLBACK}"
        models = {
            json.loads(line[6:])["model"]
            for line in response.text.splitlines()
            if line.startswith("data: {") and "choices" in line
        }
        assert models == {FALLBACK}
        assert exact_keys(server) == []

    def test_primary_answers_are_still_cached(
        self, client: TestClient, provider: PerModel, server: fakeredis.FakeServer
    ) -> None:
        first = ask(client)
        assert first.headers["X-Model-Used"] == PRIMARY
        assert len(exact_keys(server)) == 1
        assert ask(client).headers["X-Cache"] == "HIT-L1"
        assert provider.calls == [PRIMARY]

    def test_pinned_model_does_not_fall_back(self, client: TestClient, provider: PerModel) -> None:
        provider.errors[PRIMARY] = ProviderConnectionError("down")
        response = client.post(URL, json={**body(), "model": PRIMARY})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "upstream_unavailable"
        assert provider.calls == [PRIMARY]

    def test_late_fallback_keeps_the_header_on_the_primary_but_not_the_body(
        self, client: TestClient, provider: PerModel, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The primary hits its TTFT limit after the keep-alive window: the 200 and headers are
        # out already, so X-Model-Used names the model first tried; the chunks name the answerer.
        monkeypatch.setattr(upstream_module, "KEEPALIVE_INTERVAL_S", 0.05)
        provider.errors[PRIMARY] = ProviderTimeoutError("slow")
        provider.delays[PRIMARY] = 0.2
        response = ask(client, stream=True)
        assert response.status_code == 200
        assert response.headers["X-Model-Used"] == PRIMARY
        assert response.text.startswith(": keep-alive")
        assert stream_text(response.text) == f"from {FALLBACK}"
        bodies = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: {") and "choices" in line
        ]
        assert {b["model"] for b in bodies} == {FALLBACK}


class TestBreaker:
    def test_open_primary_is_skipped_then_recovers_after_the_cooldown(
        self, client: TestClient, provider: PerModel, clock: Clock
    ) -> None:
        provider.errors[PRIMARY] = ProviderTimeoutError("slow")
        for index in range(3):  # three timeouts in a row open the breaker; each is answered
            assert ask(client, f"question {index}").headers["X-Model-Used"] == FALLBACK
        provider.calls.clear()
        assert ask(client, "question 3").headers["X-Model-Used"] == FALLBACK
        assert provider.calls == [FALLBACK]  # the open primary was not called

        provider.errors.clear()
        clock.now = 30.0
        used = [ask(client, f"again {i}").headers["X-Model-Used"] for i in range(3)]
        assert used == [PRIMARY, PRIMARY, PRIMARY]  # two probes close it, then normal traffic

    def test_both_open_gives_503_with_retry_after_and_calls_nothing(
        self, client: TestClient, provider: PerModel
    ) -> None:
        provider.errors[PRIMARY] = ProviderTimeoutError("slow")
        provider.errors[FALLBACK] = ProviderTimeoutError("slow")
        for index in range(3):
            assert ask(client, f"question {index}").status_code == 504
        provider.calls.clear()
        response = ask(client, "question 3")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "upstream_unavailable"
        assert int(response.headers["Retry-After"]) >= 1
        assert provider.calls == []

    def test_both_open_stream_gives_a_real_503(
        self, client: TestClient, provider: PerModel
    ) -> None:
        provider.errors[PRIMARY] = ProviderTimeoutError("slow")
        provider.errors[FALLBACK] = ProviderTimeoutError("slow")
        for index in range(3):
            ask(client, f"question {index}")
        response = ask(client, "question 3", stream=True)
        assert response.status_code == 503
        assert int(response.headers["Retry-After"]) >= 1
