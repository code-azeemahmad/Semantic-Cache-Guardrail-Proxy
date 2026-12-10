"""T1.8: the whole gateway (real OllamaProvider, real sockets) in front of the mock.

The provider's async generator starts in the first-chunk task and continues in the
response task; only the real httpx path exercises that hand-over. Disconnects are real
TCP closes, so this is the Phase 1 exit check against the mock (T1.9 adds real Ollama).
"""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from openai import AsyncOpenAI

import gateway.api.upstream as upstream_module
from gateway.config import Settings
from gateway.main import create_app
from tests.fakes.auth import AUTH_HEADERS, TEST_KEY, make_authenticator
from tests.fakes.mock_ollama import MockOllama, Script, serve_app
from tests.fakes.ratelimit import make_rate_gate

RELEASE_DEADLINE_S = 1.0
MESSAGES: Any = [{"role": "user", "content": "hi"}]


@pytest.fixture
async def mock() -> AsyncIterator[MockOllama]:
    yield MockOllama()


@pytest.fixture
async def gateway_url(mock: MockOllama) -> AsyncIterator[str]:
    async with mock.serve() as ollama_url:
        settings = Settings(  # type: ignore[call-arg]
            _env_file=None, ollama_base_url=ollama_url, primary_model="mock-primary"
        )
        async with serve_app(
            create_app(settings, authenticator=make_authenticator(), rate_gate=make_rate_gate()),
            lifespan="on",
        ) as url:
            yield url


async def test_openai_sdk_streams_through_gateway_and_mock(
    mock: MockOllama, gateway_url: str
) -> None:
    mock.script = Script(chunks=("Hel", "lo", "!"), chunk_delay_s=0.01, usage=(7, 3))
    sdk = AsyncOpenAI(base_url=f"{gateway_url}/v1", api_key=TEST_KEY)

    stream = await sdk.chat.completions.create(
        model="default", messages=MESSAGES, stream=True, stream_options={"include_usage": True}
    )
    parts = [part async for part in stream]
    completion = await sdk.chat.completions.create(model="default", messages=MESSAGES)

    assert "".join(p.choices[0].delta.content or "" for p in parts if p.choices) == "Hello!"
    assert {p.model for p in parts} == {"mock-primary"} and len({p.id for p in parts}) == 1
    assert parts[-1].usage is not None and parts[-1].usage.total_tokens == 10
    assert completion.choices[0].message.content == "Hello!"
    assert mock.chat_requests[0]["model"] == "mock-primary"
    assert await mock.wait_until_no_open_streams(RELEASE_DEADLINE_S)


async def test_client_disconnect_mid_stream_closes_the_upstream_within_a_second(
    mock: MockOllama, gateway_url: str
) -> None:
    mock.script = Script(chunks=("tok",) * 200, chunk_delay_s=0.05)
    body = {"model": "default", "messages": MESSAGES, "stream": True}

    async with httpx.AsyncClient(base_url=gateway_url, headers=AUTH_HEADERS) as client:
        async with client.stream("POST", "/v1/chat/completions", json=body) as response:
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    break  # first token received; now hang up
    assert mock.open_streams in (0, 1)

    assert await mock.wait_until_no_open_streams(RELEASE_DEADLINE_S)


async def test_client_disconnect_before_first_token_closes_the_upstream_within_a_second(
    mock: MockOllama, gateway_url: str
) -> None:
    mock.script = Script(first_delay_s=30)
    body = {"model": "default", "messages": MESSAGES, "stream": True}

    async with httpx.AsyncClient(base_url=gateway_url, timeout=0.3, headers=AUTH_HEADERS) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.post("/v1/chat/completions", json=body)

    assert await mock.wait_until_no_open_streams(RELEASE_DEADLINE_S)


async def test_upstream_failures_reach_the_client_as_openai_errors(
    mock: MockOllama, gateway_url: str
) -> None:
    mock.script = Script(failure="overloaded_503")

    async with httpx.AsyncClient(base_url=gateway_url, headers=AUTH_HEADERS) as client:
        response = await client.post(
            "/v1/chat/completions", json={"model": "default", "messages": MESSAGES}
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "overloaded"
    assert response.headers["retry-after"] == str(upstream_module.UPSTREAM_RETRY_AFTER_S)
