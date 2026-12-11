"""T6.4: time to first token and total time limits in `OllamaProvider` (design section 6).

TTFT runs from the start of the call to the first data chunk (headers, keep-alive comments
and blank lines do not count); the total limit covers the whole call. Both are a
`ProviderTimeoutError`, which the breaker counts as a timeout.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import (
    ProviderConsumerStalledError,
    ProviderHTTPError,
    ProviderTimeoutError,
)
from gateway.providers.breaker import BreakerConfig, BreakerState
from gateway.providers.models import ModelRoute
from gateway.providers.ollama import OllamaProvider
from gateway.providers.router import ModelRouter

REQUEST = ChatCompletionRequest.model_validate(
    {"model": "default", "messages": [{"role": "user", "content": "hi"}]}
)
DONE = b"data: [DONE]\n\n"


def data(text: str) -> bytes:
    payload = {"id": "c", "model": "m", "choices": [{"delta": {"content": text}}]}
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


class Body(httpx.AsyncByteStream):
    """Yields (delay_s, bytes) steps; `closed` is set when the client closes the stream."""

    def __init__(self, steps: list[tuple[float, bytes]]) -> None:
        self.steps = steps
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for delay, piece in self.steps:
            await asyncio.sleep(delay)
            yield piece

    async def aclose(self) -> None:
        self.closed = True


def provider(
    handler: Callable[[httpx.Request], Any], ttft: float, total: float
) -> tuple[OllamaProvider, httpx.AsyncClient]:
    client = httpx.AsyncClient(
        base_url="http://ollama.test", transport=httpx.MockTransport(handler)
    )
    return OllamaProvider(client, ttft_timeout_s=ttft, total_timeout_s=total), client


async def collect(p: OllamaProvider) -> list[dict[str, Any]]:
    return [c async for c in p.stream_chat(REQUEST, "m")]


async def test_first_chunk_later_than_ttft_is_a_timeout_and_closes_the_stream() -> None:
    body = Body([(0.3, data("late")), (0, DONE)])
    p, client = provider(lambda r: httpx.Response(200, stream=body), ttft=0.1, total=5)
    started = time.monotonic()
    async with client:
        with pytest.raises(ProviderTimeoutError):
            await collect(p)
    assert time.monotonic() - started < 0.25
    assert body.closed


async def test_slow_response_headers_count_against_ttft() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.4)  # Ollama loading the model
        return httpx.Response(200, stream=Body([(0, data("x")), (0, DONE)]))

    p, client = provider(handler, ttft=0.1, total=5)
    async with client:
        with pytest.raises(ProviderTimeoutError):
            await collect(p)


async def test_keep_alive_comments_do_not_satisfy_ttft() -> None:
    body = Body([(0.05, b": keep-alive\n\n")] * 6 + [(0, data("x")), (0, DONE)])
    p, client = provider(lambda r: httpx.Response(200, stream=body), ttft=0.15, total=5)
    async with client:
        with pytest.raises(ProviderTimeoutError):
            await collect(p)


async def test_ttft_ends_at_the_first_chunk_so_the_rest_may_take_longer() -> None:
    steps = [(0.02, data("a")), (0.08, data("b")), (0.08, data("c")), (0, DONE)]
    p, client = provider(lambda r: httpx.Response(200, stream=Body(steps)), ttft=0.1, total=5)
    async with client:
        chunks = await collect(p)
    assert len(chunks) == 3  # 0.18 s in all, over the 0.1 s TTFT


async def test_a_stream_that_never_ends_hits_the_total_limit() -> None:
    steps = [(0.03, data("x"))] * 100
    body = Body(steps)
    p, client = provider(lambda r: httpx.Response(200, stream=body), ttft=0.1, total=0.2)
    started = time.monotonic()
    got = 0
    async with client:
        with pytest.raises(ProviderTimeoutError):
            async for _ in p.stream_chat(REQUEST, "m"):
                got += 1
    assert 3 <= got < 10
    assert time.monotonic() - started < 0.4
    assert body.closed


async def test_chat_uses_the_same_limits() -> None:
    body = Body([(0.3, data("late")), (0, DONE)])
    p, client = provider(lambda r: httpx.Response(200, stream=body), ttft=0.1, total=5)
    async with client:
        with pytest.raises(ProviderTimeoutError):
            await p.chat(REQUEST, "m")


async def test_a_slow_consumer_past_the_total_limit_is_not_a_model_failure() -> None:
    steps = [(0, data("a")), (0, data("b")), (0, DONE)]
    p, client = provider(lambda r: httpx.Response(200, stream=Body(steps)), ttft=1, total=0.15)
    stream = p.stream_chat(REQUEST, "m")
    async with client:
        await anext(stream)
        await asyncio.sleep(0.3)  # the client is not reading; the model is waiting on us
        with pytest.raises(ProviderConsumerStalledError) as caught:
            await anext(stream)
    assert isinstance(caught.value, ProviderTimeoutError)
    assert caught.value.counts_as_failure is False


async def test_closing_early_closes_the_upstream_stream() -> None:
    body = Body([(0, data("a")), (0.5, data("b")), (0, DONE)])
    p, client = provider(lambda r: httpx.Response(200, stream=body), ttft=1, total=5)
    async with client:
        stream = p.stream_chat(REQUEST, "m")
        await anext(stream)
        await stream.aclose()
    assert body.closed


async def test_router_with_the_real_provider_falls_back_on_a_ttft_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        delay = 0.4 if model == "primary" else 0
        return httpx.Response(200, stream=Body([(delay, data(f"from {model}")), (0, DONE)]))

    p, client = provider(handler, ttft=0.1, total=5)
    router = ModelRouter(p, BreakerConfig())
    stream = router.stream(REQUEST, ModelRoute("default", "primary", "fallback"))
    async with client:
        texts = [c["choices"][0]["delta"]["content"] async for c in stream]
    assert texts == ["from fallback"]
    assert (stream.model, stream.fallback) == ("fallback", True)


async def test_a_stalled_client_never_opens_the_breaker() -> None:
    steps = [(0, data("a")), (0, data("b")), (0, DONE)]
    p, client = provider(lambda r: httpx.Response(200, stream=Body(steps)), ttft=1, total=0.05)
    router = ModelRouter(p, BreakerConfig())
    route = ModelRoute("m", "primary", None)
    async with client:
        for _ in range(5):
            stream = router.stream(REQUEST, route)
            await anext(stream)
            await asyncio.sleep(0.1)
            with pytest.raises(ProviderConsumerStalledError):
                await anext(stream)
    assert router.state("primary") is BreakerState.CLOSED


async def test_a_prompt_answer_inside_both_limits_is_untouched() -> None:
    steps = [(0, data("ok")), (0, DONE)]
    p, client = provider(lambda r: httpx.Response(200, stream=Body(steps)), ttft=1, total=2)
    async with client:
        result = await p.chat(REQUEST, "m")
    assert result.content == "ok"


async def test_timeout_message_has_no_prompt_or_model_text() -> None:
    body = Body([(0.3, data("late"))])
    p, client = provider(lambda r: httpx.Response(200, stream=body), ttft=0.05, total=5)
    async with client:
        with pytest.raises(ProviderTimeoutError) as caught:
            await collect(p)
    assert str(caught.value) == "upstream timed out"


def test_defaults_follow_the_design() -> None:
    p = OllamaProvider(httpx.AsyncClient())
    assert (p.ttft_timeout_s, p.total_timeout_s) == (20.0, 120.0)


@pytest.mark.parametrize(
    ("status", "counts"), [(503, False), (500, True), (502, True), (400, False)]
)
async def test_ollama_overload_is_not_a_breaker_failure(status: int, counts: bool) -> None:
    p, client = provider(lambda r: httpx.Response(status), ttft=1, total=2)
    async with client:
        with pytest.raises(ProviderHTTPError) as caught:
            await collect(p)
    assert caught.value.counts_as_failure is counts
