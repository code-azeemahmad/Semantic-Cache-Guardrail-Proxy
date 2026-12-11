"""T1.8: the mock Ollama, driven through the real OllamaProvider over a loopback socket."""

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import (
    ProviderConnectionError,
    ProviderHTTPError,
    ProviderProtocolError,
    ProviderTimeoutError,
)
from gateway.providers.ollama import OllamaProvider
from tests.fakes.mock_ollama import EMBED_DIM, MockOllama, Script, embedding

REQUEST = ChatCompletionRequest.model_validate(
    {"model": "default", "messages": [{"role": "user", "content": "hi"}]}
)


@pytest.fixture
async def mock() -> AsyncIterator[MockOllama]:
    yield MockOllama()


@pytest.fixture
async def provider(mock: MockOllama) -> AsyncIterator[OllamaProvider]:
    async with mock.serve() as url, httpx.AsyncClient(base_url=url, timeout=2.0) as client:
        yield OllamaProvider(client)


async def collect(provider: OllamaProvider) -> list[dict[str, object]]:
    return [chunk async for chunk in provider.stream_chat(REQUEST, "real-model")]


async def test_scripted_chunks_stream_with_usage_and_done(
    mock: MockOllama, provider: OllamaProvider
) -> None:
    mock.script = Script(chunks=("a", "b", "c"), chunk_delay_s=0.01, usage=(5, 3))

    result = await provider.chat(REQUEST, "real-model")

    assert result.content == "abc" and result.finish_reason == "stop"
    assert result.usage is not None and (
        result.usage.prompt_tokens,
        result.usage.completion_tokens,
    ) == (5, 3)
    sent = mock.chat_requests[-1]
    assert sent["model"] == "real-model" and sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}
    assert mock.open_streams == 0


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("http_500", ProviderHTTPError),
        ("overloaded_503", ProviderHTTPError),
        ("malformed_json", ProviderProtocolError),
        ("truncate", ProviderProtocolError),
        ("drop", ProviderConnectionError),
    ],
)
async def test_injected_failures_reach_the_provider_as_typed_errors(
    mock: MockOllama, provider: OllamaProvider, failure: str, expected: type[Exception]
) -> None:
    mock.script = Script(failure=failure)  # type: ignore[arg-type]

    with pytest.raises(expected):
        await collect(provider)


async def test_overloaded_503_is_not_a_breaker_failure(
    mock: MockOllama, provider: OllamaProvider
) -> None:
    mock.script = Script(failure="overloaded_503")

    with pytest.raises(ProviderHTTPError) as caught:
        await collect(provider)

    assert caught.value.status_code == 503 and caught.value.counts_as_failure is False


async def test_delay_before_first_token_past_the_read_timeout_is_a_timeout(
    mock: MockOllama,
) -> None:
    mock.script = Script(first_delay_s=1.0)
    async with mock.serve() as url, httpx.AsyncClient(base_url=url, timeout=0.2) as client:
        with pytest.raises(ProviderTimeoutError):
            await collect(OllamaProvider(client))


async def test_closing_the_stream_early_drops_open_streams_to_zero(
    mock: MockOllama, provider: OllamaProvider
) -> None:
    mock.script = Script(chunks=("a",) * 100, chunk_delay_s=0.05)
    stream = provider.stream_chat(REQUEST, "real-model")
    await anext(stream)
    assert mock.open_streams == 1

    await stream.aclose()  # type: ignore[attr-defined]

    assert await mock.wait_until_no_open_streams(timeout_s=1.0)


async def test_embed_returns_deterministic_unit_vectors(mock: MockOllama) -> None:
    async with mock.serve() as url, httpx.AsyncClient(base_url=url) as client:
        response = await client.post(
            "/api/embed", json={"model": "embed", "input": ["search_query: a", "search_query: b"]}
        )

    vectors = response.json()["embeddings"]
    assert len(vectors) == 2 and all(len(v) == EMBED_DIM for v in vectors)
    assert vectors[0] == embedding("search_query: a") != vectors[1]
    assert abs(sum(x * x for x in vectors[0]) - 1.0) < 1e-9
    assert mock.embed_requests[-1]["model"] == "embed"


async def test_health_check_passes_against_the_mock(provider: OllamaProvider) -> None:
    assert await provider.health_check() is True


async def test_a_failure_can_target_one_model_only(
    mock: MockOllama, provider: OllamaProvider
) -> None:
    mock.script = Script(failure="http_500", fail_models=frozenset({"primary-x"}))

    with pytest.raises(ProviderHTTPError) as caught:
        [c async for c in provider.stream_chat(REQUEST, "primary-x")]
    answered = [c async for c in provider.stream_chat(REQUEST, "fallback-y")]

    assert caught.value.status_code == 500
    assert answered and all(c["model"] == "fallback-y" for c in answered)


async def test_a_gate_holds_every_stream_until_it_is_set(
    mock: MockOllama, provider: OllamaProvider
) -> None:
    mock.gate = asyncio.Event()
    pending = asyncio.create_task(collect(provider))
    await asyncio.sleep(0.2)
    held = not pending.done()

    mock.gate.set()
    chunks = await asyncio.wait_for(pending, timeout=2)

    assert held and chunks
