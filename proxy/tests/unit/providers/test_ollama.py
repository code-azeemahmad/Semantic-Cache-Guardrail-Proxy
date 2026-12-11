import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx

from gateway.api.schemas import ChatCompletionRequest, ChatMessage
from gateway.providers.base import (
    ChatResult,
    ModelProvider,
    ProviderConnectionError,
    ProviderHTTPError,
    ProviderProtocolError,
    ProviderStreamError,
    ProviderTimeoutError,
    Usage,
)
from gateway.providers.ollama import OllamaProvider, build_payload

BASE = "http://ollama.test:11434"
PROMPT = "my email is jane@example.com"


def request(**overrides: Any) -> ChatCompletionRequest:
    body: dict[str, Any] = {"model": "default", "messages": [{"role": "user", "content": PROMPT}]}
    body.update(overrides)
    return ChatCompletionRequest.model_validate(body)


def chunk(content: str | None = None, finish: str | None = None, **extra: Any) -> str:
    delta = {} if content is None else {"content": content}
    payload = {
        "id": "chatcmpl-up",
        "object": "chat.completion.chunk",
        "model": "qwen2.5:3b",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        **extra,
    }
    return "data: " + json.dumps(payload) + "\n\n"


USAGE_CHUNK = (
    "data: "
    + json.dumps(
        {
            "id": "chatcmpl-up",
            "object": "chat.completion.chunk",
            "model": "qwen2.5:3b",
            "choices": [],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
        }
    )
    + "\n\n"
)
HAPPY_STREAM = (
    chunk("Hel")
    + ": keep-alive\n\n"
    + chunk("lo", finish="stop")
    + USAGE_CHUNK
    + "data: [DONE]\n\n"
)


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=BASE) as http:
        yield http


def mock_chat(router: respx.MockRouter, **kwargs: Any) -> respx.Route:
    return router.post("/v1/chat/completions").mock(**kwargs)


async def collect(provider: OllamaProvider, req: ChatCompletionRequest) -> list[dict[str, Any]]:
    return [c async for c in provider.stream_chat(req, "qwen2.5:3b")]


def test_provider_satisfies_the_protocol(client: httpx.AsyncClient) -> None:
    assert isinstance(OllamaProvider(client), ModelProvider)


def test_payload_always_streams_with_usage_and_uses_the_real_model() -> None:
    payload = build_payload(request(stream=False), "qwen2.5:3b")

    assert payload["model"] == "qwen2.5:3b"
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}


def test_payload_forwards_only_known_fields_and_drops_gateway_and_unknown_ones() -> None:
    req = request(temperature=0.3, max_tokens=50, stop="\n", seed=1, cache="bypass", user="u1")

    payload = build_payload(req, "qwen2.5:3b")

    assert payload["temperature"] == 0.3
    assert payload["max_tokens"] == 50
    assert payload["stop"] == "\n"
    assert payload["seed"] == 1
    assert "cache" not in payload
    assert "user" not in payload
    assert "top_p" not in payload
    assert payload["messages"] == [{"role": "user", "content": PROMPT}]


async def test_stream_yields_chunks_in_order_and_skips_comments(client: httpx.AsyncClient) -> None:
    with respx.mock(base_url=BASE) as router:
        route = mock_chat(router, return_value=httpx.Response(200, text=HAPPY_STREAM))

        chunks = await collect(OllamaProvider(client), request())

    assert [c["choices"][0]["delta"].get("content") for c in chunks[:2]] == ["Hel", "lo"]
    assert chunks[-1]["usage"]["completion_tokens"] == 2
    sent = json.loads(route.calls.last.request.content)
    assert sent["stream"] is True


async def test_stream_without_done_marker_is_a_protocol_error(client: httpx.AsyncClient) -> None:
    with respx.mock(base_url=BASE) as router:
        mock_chat(router, return_value=httpx.Response(200, text=chunk("partial")))

        with pytest.raises(ProviderProtocolError):
            await collect(OllamaProvider(client), request())


@pytest.mark.parametrize("line", ["data: {oops\n\n", "data: [1, 2]\n\n"])
async def test_invalid_or_non_object_event_is_a_protocol_error(
    client: httpx.AsyncClient, line: str
) -> None:
    with respx.mock(base_url=BASE) as router:
        mock_chat(router, return_value=httpx.Response(200, text=line))

        with pytest.raises(ProviderProtocolError):
            await collect(OllamaProvider(client), request())


async def test_error_event_mid_stream_raises_stream_error(client: httpx.AsyncClient) -> None:
    body = chunk("Hi") + 'data: {"error": {"message": "model crashed"}}\n\n'
    with respx.mock(base_url=BASE) as router:
        mock_chat(router, return_value=httpx.Response(200, text=body))

        with pytest.raises(ProviderStreamError) as caught:
            await collect(OllamaProvider(client), request())

    assert caught.value.counts_as_failure is True


@pytest.mark.parametrize(
    ("status", "counts_as_failure"),
    # 404: the configured model is missing on the server (the gateway only sends model names
    # from config), so it counts against that model and triggers the fallback (T6.7)
    [(500, True), (502, True), (503, False), (404, True), (400, False), (422, False)],
)
async def test_http_status_errors_follow_breaker_failure_rules(
    client: httpx.AsyncClient, status: int, counts_as_failure: bool
) -> None:
    with respx.mock(base_url=BASE) as router:
        mock_chat(router, return_value=httpx.Response(status, text=f"echo: {PROMPT}"))

        with pytest.raises(ProviderHTTPError) as caught:
            await collect(OllamaProvider(client), request())

    assert caught.value.status_code == status
    assert caught.value.counts_as_failure is counts_as_failure
    assert PROMPT not in str(caught.value)


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (httpx.ConnectError("refused"), ProviderConnectionError),
        (httpx.ConnectTimeout("slow connect"), ProviderTimeoutError),
        (httpx.ReadTimeout("slow read"), ProviderTimeoutError),
        (httpx.DecodingError("bad gzip"), ProviderProtocolError),
        (httpx.TooManyRedirects("loop"), ProviderProtocolError),
    ],
)
async def test_transport_failures_are_mapped(
    client: httpx.AsyncClient, raised: Exception, expected: type[Exception]
) -> None:
    with respx.mock(base_url=BASE) as router:
        mock_chat(router, side_effect=raised)

        with pytest.raises(expected) as caught:
            await collect(OllamaProvider(client), request())

    assert caught.value.counts_as_failure is True  # type: ignore[attr-defined]


async def test_chat_accumulates_stream_into_one_result(client: httpx.AsyncClient) -> None:
    with respx.mock(base_url=BASE) as router:
        mock_chat(router, return_value=httpx.Response(200, text=HAPPY_STREAM))

        result = await OllamaProvider(client).chat(request(), "qwen2.5:3b")

    assert result == ChatResult(
        id="chatcmpl-up",
        model="qwen2.5:3b",
        content="Hello",
        finish_reason="stop",
        usage=Usage(prompt_tokens=9, completion_tokens=2),
    )


async def test_chat_without_usage_chunk_has_no_usage(client: httpx.AsyncClient) -> None:
    with respx.mock(base_url=BASE) as router:
        body = chunk("Hi", finish="length") + "data: [DONE]\n\n"
        mock_chat(router, return_value=httpx.Response(200, text=body))

        result = await OllamaProvider(client).chat(request(), "qwen2.5:3b")

    assert result.content == "Hi"
    assert result.finish_reason == "length"
    assert result.usage is None


@pytest.mark.parametrize(
    ("response", "healthy"),
    [
        ({"return_value": httpx.Response(200, json={"models": []})}, True),
        ({"return_value": httpx.Response(500)}, False),
        ({"side_effect": httpx.ConnectError("down")}, False),
        ({"side_effect": httpx.ReadTimeout("slow")}, False),
    ],
)
async def test_health_check(
    client: httpx.AsyncClient, response: dict[str, Any], healthy: bool
) -> None:
    with respx.mock(base_url=BASE) as router:
        router.get("/api/tags").mock(**response)

        assert await OllamaProvider(client).health_check() is healthy


async def test_a_lone_surrogate_in_the_prompt_is_sent_as_escaped_json(
    client: httpx.AsyncClient,
) -> None:
    # The API rejects lone surrogates (400); the provider still never fails on one (defense
    # in depth): the body goes out as escaped ASCII JSON, not UTF-8.
    message = ChatMessage.model_construct(role="user", content="a\ud800b")
    odd = request().model_copy(update={"messages": [message]})
    with respx.mock(base_url=BASE) as router:
        route = mock_chat(router, return_value=httpx.Response(200, text=HAPPY_STREAM))

        chunks = await collect(OllamaProvider(client), odd)

    sent = route.calls.last.request
    assert chunks
    assert b"\\ud800" in sent.content
    assert sent.headers["content-type"] == "application/json"
    assert json.loads(sent.content)["messages"][0]["content"] == "a\ud800b"
