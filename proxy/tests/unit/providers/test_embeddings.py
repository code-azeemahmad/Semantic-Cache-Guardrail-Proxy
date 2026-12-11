"""T5.1: the embedding client (`/api/embed`, `search_query: ` prefix, dimension check)."""

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx

from gateway.providers.embeddings import (
    EMBED_PATH,
    QUERY_PREFIX,
    Embedder,
    EmbeddingDimensionError,
    EmbeddingError,
    EmbeddingProtocolError,
    EmbeddingUnavailableError,
    OllamaEmbedder,
)
from tests.fakes.mock_ollama import EMBED_DIM, MockOllama, embedding

BASE = "http://ollama.test:11434"
MODEL = "embed-model"
DIM = 8
PROMPT = "my email is jane@example.com"
UPSTREAM_CANARY = "upstream-body-canary-4711"


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=BASE) as http:
        yield http


def make(client: httpx.AsyncClient, dim: int = DIM) -> OllamaEmbedder:
    return OllamaEmbedder(client, model=MODEL, dim=dim, timeout_s=0.25)


def body(*vectors: list[Any]) -> dict[str, Any]:
    return {"model": MODEL, "embeddings": list(vectors)}


def vector(dim: int = DIM) -> list[float]:
    return [0.5] * dim


async def embed_with(client: httpx.AsyncClient, **mock: Any) -> tuple[float, ...]:
    with respx.mock(base_url=BASE) as router:
        router.post(EMBED_PATH).mock(**mock)
        return await make(client).embed(PROMPT)


def test_embedder_satisfies_the_protocol(client: httpx.AsyncClient) -> None:
    assert isinstance(make(client), Embedder)


@pytest.mark.parametrize("dim", [0, -1])
def test_non_positive_dimension_is_rejected(client: httpx.AsyncClient, dim: int) -> None:
    with pytest.raises(ValueError):
        make(client, dim=dim)


@pytest.mark.parametrize("timeout_s", [0, -0.1])
def test_non_positive_timeout_is_rejected(client: httpx.AsyncClient, timeout_s: float) -> None:
    with pytest.raises(ValueError):
        OllamaEmbedder(client, model=MODEL, dim=DIM, timeout_s=timeout_s)


@pytest.mark.parametrize(
    "text", [PROMPT, "  spaced\nnew line\ttab ", "ünïcödé 3² ½ 日本語", "search_query: already"]
)
async def test_payload_has_prefix_once_model_and_no_truncation(
    client: httpx.AsyncClient, text: str
) -> None:
    with respx.mock(base_url=BASE) as router:
        route = router.post(EMBED_PATH).mock(return_value=httpx.Response(200, json=body(vector())))

        await make(client).embed(text)

    sent = json.loads(route.calls.last.request.content)
    assert sent == {"model": MODEL, "input": QUERY_PREFIX + text, "truncate": False}


def test_prefix_is_the_documented_one() -> None:
    assert QUERY_PREFIX == "search_query: "


async def test_returns_an_immutable_tuple_of_floats(client: httpx.AsyncClient) -> None:
    values = [0.1, -0.2, 0, 1, 0.5, -1, 0.25, 0.75]

    result = await embed_with(client, return_value=httpx.Response(200, json=body(values)))

    assert isinstance(result, tuple)
    assert result == tuple(float(v) for v in values)
    assert all(type(v) is float for v in result)


async def test_deadline_bounds_the_whole_call(client: httpx.AsyncClient) -> None:
    # httpx timeouts are per phase; a slow upstream must still fail within timeout_s.
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=body(vector()))

    with respx.mock(base_url=BASE, assert_all_called=False) as router:  # cancelled
        router.post(EMBED_PATH).mock(side_effect=slow)
        embedder = OllamaEmbedder(client, model=MODEL, dim=DIM, timeout_s=0.05)
        started = time.perf_counter()

        with pytest.raises(EmbeddingUnavailableError) as caught:
            await embedder.embed(PROMPT)

    assert time.perf_counter() - started < 1.0
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


async def test_cancellation_propagates_unwrapped(client: httpx.AsyncClient) -> None:
    started = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(5)
        return httpx.Response(200, json=body(vector()))

    with respx.mock(base_url=BASE, assert_all_called=False) as router:  # cancelled
        router.post(EMBED_PATH).mock(side_effect=hang)
        task = asyncio.create_task(make(client).embed(PROMPT))
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task


async def test_lone_surrogate_is_escaped_not_an_encode_error(client: httpx.AsyncClient) -> None:
    text = "jane@example.com \ud800 tail"

    with respx.mock(base_url=BASE) as router:
        route = router.post(EMBED_PATH).mock(return_value=httpx.Response(200, json=body(vector())))

        result = await make(client).embed(text)

    raw = route.calls.last.request.content
    assert raw.isascii()
    assert b"\\ud800" in raw
    assert json.loads(raw)["input"] == QUERY_PREFIX + text
    assert route.calls.last.request.headers["content-type"] == "application/json"
    assert len(result) == DIM


async def test_absurdly_nested_body_is_a_protocol_error(client: httpx.AsyncClient) -> None:
    with pytest.raises(EmbeddingProtocolError):
        await embed_with(client, return_value=httpx.Response(200, text="[" * 200_000))


@pytest.mark.parametrize("dim", [DIM - 1, DIM + 1, 0])
async def test_wrong_dimension_is_rejected(client: httpx.AsyncClient, dim: int) -> None:
    with pytest.raises(EmbeddingDimensionError):
        await embed_with(client, return_value=httpx.Response(200, json=body(vector(dim))))


@pytest.mark.parametrize(
    "payload",
    [
        body(),  # zero vectors
        body(vector(), vector()),  # two vectors for one input
        {"model": MODEL},  # embeddings missing
        {"model": MODEL, "embeddings": "nope"},
        {"model": MODEL, "embeddings": [{"0": 1.0}]},
        body([*vector(DIM - 1), "0.5"]),
        body([*vector(DIM - 1), True]),
        body([*vector(DIM - 1), None]),
        [vector()],  # top level is not an object
    ],
    ids=["none", "two", "missing", "not-list", "not-vector", "string", "bool", "null", "array"],
)
async def test_malformed_body_is_a_protocol_error(client: httpx.AsyncClient, payload: Any) -> None:
    with pytest.raises(EmbeddingProtocolError):
        await embed_with(client, return_value=httpx.Response(200, json=payload))


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
async def test_non_finite_values_are_a_protocol_error(client: httpx.AsyncClient, bad: str) -> None:
    raw = '{"embeddings": [[' + ", ".join(["0.5"] * (DIM - 1) + [bad]) + "]]}"

    with pytest.raises(EmbeddingProtocolError):
        await embed_with(client, return_value=httpx.Response(200, text=raw))


async def test_huge_number_that_overflows_float_is_a_protocol_error(
    client: httpx.AsyncClient,
) -> None:
    huge = 10**400  # a JSON integer; float() would raise OverflowError
    raw = '{"embeddings": [[' + ", ".join(["0.5"] * (DIM - 1) + [str(huge)]) + "]]}"

    with pytest.raises(EmbeddingProtocolError):
        await embed_with(client, return_value=httpx.Response(200, text=raw))


async def test_non_json_body_is_a_protocol_error(client: httpx.AsyncClient) -> None:
    with pytest.raises(EmbeddingProtocolError):
        await embed_with(client, return_value=httpx.Response(200, text="<html>oops</html>"))


@pytest.mark.parametrize("status", [400, 404, 500, 503])
async def test_http_error_is_unavailable(client: httpx.AsyncClient, status: int) -> None:
    error = {"error": f"input length exceeds the context length {UPSTREAM_CANARY}"}

    with pytest.raises(EmbeddingUnavailableError) as caught:
        await embed_with(client, return_value=httpx.Response(status, json=error))

    assert str(status) in str(caught.value)


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.PoolTimeout("full")]
)
async def test_transport_failure_is_unavailable(
    client: httpx.AsyncClient, exc: httpx.HTTPError
) -> None:
    with pytest.raises(EmbeddingUnavailableError):
        await embed_with(client, side_effect=exc)


async def test_every_error_is_an_embedding_error() -> None:
    for cls in (EmbeddingUnavailableError, EmbeddingProtocolError, EmbeddingDimensionError):
        assert issubclass(cls, EmbeddingError)


ERROR_CASES: list[dict[str, Any]] = [
    {"return_value": httpx.Response(400, json={"error": f"{PROMPT} {UPSTREAM_CANARY}"})},
    {"return_value": httpx.Response(200, text=f"not json {PROMPT} {UPSTREAM_CANARY}")},
    {"return_value": httpx.Response(200, json={"embeddings": [[PROMPT, UPSTREAM_CANARY]]})},
    {"return_value": httpx.Response(200, json=body(vector(3)))},
    {"side_effect": httpx.ConnectError(f"refused {PROMPT}")},
    {"side_effect": httpx.ReadTimeout(f"slow {PROMPT}")},
    {"return_value": httpx.Response(200, text="[" * 200_000)},
]


@pytest.mark.parametrize("mock", ERROR_CASES)
async def test_error_messages_never_echo_the_prompt_or_upstream_body(
    client: httpx.AsyncClient, mock: dict[str, Any]
) -> None:
    with pytest.raises(EmbeddingError) as caught:
        await embed_with(client, **mock)

    chain: list[BaseException] = []
    exc: BaseException | None = caught.value
    while exc is not None and len(chain) < 10:
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    text = " ".join(str(e) + repr(e) + repr(e.args) for e in chain)
    assert len(chain) == 1  # nothing chained: an httpx error's request holds the prompt
    assert PROMPT not in text
    assert "jane" not in text
    assert UPSTREAM_CANARY not in text


# Through the mock Ollama on a real loopback socket (no containers).


@pytest.fixture
async def mock() -> AsyncIterator[MockOllama]:
    yield MockOllama()


@pytest.fixture
async def served(mock: MockOllama) -> AsyncIterator[OllamaEmbedder]:
    async with mock.serve() as url, httpx.AsyncClient(base_url=url) as http:
        yield OllamaEmbedder(http, model=MODEL, dim=EMBED_DIM, timeout_s=2.0)


async def test_mock_ollama_same_text_same_vector(mock: MockOllama, served: OllamaEmbedder) -> None:
    first = await served.embed("What is the capital of France?")
    second = await served.embed("What is the capital of France?")

    assert first == second
    assert len(first) == EMBED_DIM
    assert math.isclose(sum(v * v for v in first), 1.0, rel_tol=1e-9)
    assert list(first) == embedding(QUERY_PREFIX + "What is the capital of France?")
    assert [r["input"] for r in mock.embed_requests] == [
        QUERY_PREFIX + "What is the capital of France?"
    ] * 2
    assert all(r["model"] == MODEL and r["truncate"] is False for r in mock.embed_requests)


async def test_mock_ollama_different_texts_differ(served: OllamaEmbedder) -> None:
    assert await served.embed("refund window 30 days") != await served.embed("refund window 60")


async def test_mock_ollama_dimension_mismatch_is_rejected(mock: MockOllama) -> None:
    async with mock.serve() as url, httpx.AsyncClient(base_url=url) as http:
        embedder = OllamaEmbedder(http, model=MODEL, dim=EMBED_DIM + 1, timeout_s=2.0)

        with pytest.raises(EmbeddingDimensionError):
            await embedder.embed("hello")


async def test_mock_ollama_down_is_unavailable() -> None:
    async with httpx.AsyncClient(base_url="http://127.0.0.1:9") as http:
        embedder = OllamaEmbedder(http, model=MODEL, dim=EMBED_DIM, timeout_s=0.5)

        with pytest.raises(EmbeddingUnavailableError):
            await embedder.embed("hello")
