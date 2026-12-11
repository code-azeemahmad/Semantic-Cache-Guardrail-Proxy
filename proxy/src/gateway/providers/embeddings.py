"""Embedding client over Ollama's native `/api/embed` (docs/design.md section 5).

Kept apart from `ModelProvider`: an embedding failure only skips L2 (FM-9) and never counts
toward the chat breaker. The `search_query: ` prefix is added here and nowhere else.
`truncate` is off, so an input longer than the model's context is an error (skip L2) rather
than silently cut: two long prompts with the same start would otherwise share a vector.

Error messages are fixed text: never the input, the response body or upstream error text,
and no httpx exception is chained to them. Callers still log `error_class` only.
"""

import asyncio
import json
import math
from typing import Any, Protocol, runtime_checkable

import httpx

EMBED_PATH = "/api/embed"
QUERY_PREFIX = "search_query: "
JSON_HEADERS = {"content-type": "application/json"}


@runtime_checkable
class Embedder(Protocol):
    async def embed(self, text: str) -> tuple[float, ...]:
        """Return the query vector for `text`; raise `EmbeddingError` on any failure."""
        ...


class EmbeddingError(Exception):
    """Base class. Messages never contain the input or upstream text."""


class EmbeddingUnavailableError(EmbeddingError):
    """Connection failure, timeout or an HTTP error status (incl. input too long)."""


class EmbeddingProtocolError(EmbeddingError):
    """The response body is not exactly one finite numeric vector."""


class EmbeddingDimensionError(EmbeddingError):
    """The vector does not have the configured dimension."""


def _to_float(value: Any) -> float:
    # bool is an int subclass: a vector of true/false is a broken upstream, not numbers.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise EmbeddingProtocolError("embedding contains a non-numeric value")
    try:
        number = float(value)
    except OverflowError as exc:
        raise EmbeddingProtocolError("embedding contains a non-finite value") from exc
    if not math.isfinite(number):
        raise EmbeddingProtocolError("embedding contains a non-finite value")
    return number


def parse_vector(payload: Any, dim: int) -> tuple[float, ...]:
    """Validate an `/api/embed` body for one input and return its vector."""
    embeddings = payload.get("embeddings") if isinstance(payload, dict) else None
    if not isinstance(embeddings, list) or len(embeddings) != 1:
        raise EmbeddingProtocolError("upstream did not return exactly one embedding")
    raw = embeddings[0]
    if not isinstance(raw, list):
        raise EmbeddingProtocolError("embedding is not a list of numbers")
    vector = tuple(_to_float(value) for value in raw)
    if len(vector) != dim:
        raise EmbeddingDimensionError(f"embedding has {len(vector)} dimensions, expected {dim}")
    return vector


class OllamaEmbedder:
    def __init__(self, client: httpx.AsyncClient, model: str, dim: int, timeout_s: float) -> None:
        if dim <= 0:
            raise ValueError("dim must be positive")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self._client = client
        self._model = model
        self._dim = dim
        self._timeout_s = timeout_s

    def _body(self, text: str) -> bytes:
        # ensure_ascii: a lone surrogate (valid JSON "\ud800") becomes an escape. Letting httpx
        # encode it would raise UnicodeEncodeError holding the whole prompt (cache/keys.py).
        payload = {"model": self._model, "input": QUERY_PREFIX + text, "truncate": False}
        return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")

    async def embed(self, text: str) -> tuple[float, ...]:
        """One deadline for the whole call (`timeout_s`): httpx timeouts are per phase.

        Errors are raised outside the `except` blocks, so no httpx exception (whose request
        holds the prompt) is chained as `__cause__` or `__context__`. Cancellation propagates.
        """
        failure: str | None = None
        try:
            async with asyncio.timeout(self._timeout_s):
                response = await self._client.post(
                    EMBED_PATH, content=self._body(text), headers=JSON_HEADERS
                )
        except TimeoutError:
            failure = "embedding request timed out"
        except httpx.TimeoutException:
            failure = "embedding request timed out"
        except httpx.HTTPError:
            failure = "embedding request failed"
        if failure is not None:
            raise EmbeddingUnavailableError(failure)
        if response.status_code >= 400:
            raise EmbeddingUnavailableError(
                f"embedding upstream returned HTTP {response.status_code}"
            )
        body: Any = None
        try:
            body = response.json()
        except (ValueError, RecursionError):  # bad JSON, bad UTF-8, absurd nesting
            failure = "embedding response is not valid JSON"
        if failure is not None:
            raise EmbeddingProtocolError(failure)
        return parse_vector(body, self._dim)
