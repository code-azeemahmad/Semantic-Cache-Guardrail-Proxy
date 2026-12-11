"""The ModelProvider protocol, its result types and provider errors.

The router (Phase 6) depends only on this module, never on Ollama specifics.
`counts_as_failure` follows docs/design.md section 6: connection errors, timeouts, 5xx
(except an overloaded 503) and 404 (the configured model is missing on the server) count
toward the breaker; other 4xx do not.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from gateway.api.schemas import ChatCompletionRequest

ChatChunk = dict[str, Any]  # one parsed OpenAI `chat.completion.chunk`
OVERLOADED_STATUS = 503
MODEL_MISSING_STATUS = 404  # Ollama: model not found; only config names are sent


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int


@dataclass(frozen=True)
class ChatResult:
    id: str
    model: str
    content: str
    finish_reason: str | None
    usage: Usage | None


@runtime_checkable
class ModelProvider(Protocol):
    def stream_chat(self, request: ChatCompletionRequest, model: str) -> AsyncIterator[ChatChunk]:
        """Yield parsed chunks; the stream ends only after the upstream `[DONE]`."""
        ...

    async def chat(self, request: ChatCompletionRequest, model: str) -> ChatResult:
        """Run a completion and return the accumulated answer."""
        ...

    async def health_check(self) -> bool:
        """True when the upstream answers; never raises."""
        ...


class ProviderError(Exception):
    """Base class. Messages never contain prompt or answer text."""

    counts_as_failure = True


class ProviderConnectionError(ProviderError):
    pass


class ProviderTimeoutError(ProviderError):
    pass


class ProviderConsumerStalledError(ProviderTimeoutError):
    """The total limit ran out while the caller was not reading (a slow client): the model
    was not at fault, so this is not a breaker failure."""

    counts_as_failure = False


class ProviderProtocolError(ProviderError):
    """Malformed or truncated upstream response."""


class ProviderStreamError(ProviderError):
    """The upstream reported an error after the stream started."""


class ProviderHTTPError(ProviderError):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"upstream returned HTTP {status_code}")
        self.status_code = status_code
        self.counts_as_failure = (
            status_code >= 500 and status_code != OVERLOADED_STATUS
        ) or status_code == MODEL_MISSING_STATUS


class BreakerOpenError(ProviderError):
    """Every model this request may use has an open breaker: nothing was called."""

    counts_as_failure = False

    def __init__(self, retry_after_s: float) -> None:
        super().__init__("no model is accepting calls")
        self.retry_after_s = retry_after_s
