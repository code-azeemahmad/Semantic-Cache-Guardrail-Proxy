"""Primary/fallback routing with one circuit breaker per model (docs/design.md section 6).

`ModelRouter` wraps a `ModelProvider`. For a `ModelRoute` it tries the primary, then the
fallback (if the route has one), skipping a model whose breaker is open. It falls back only
when the primary fails *before the first chunk reached the caller* and the failure counts
against the model (`ProviderError.counts_as_failure`); a client 4xx other than 404 (model
missing) or Ollama's overloaded 503 is raised as it is. Once a chunk has been yielded an
error is never retried, so two models' text is never spliced.

Each call holds one breaker `Permit` and reports exactly one `Outcome` for it, on every exit:
success when the answer ended normally, timeout or failure per the provider error, and
`IGNORED` for a non-counting error, a cancelled call or a stream closed early. The breaker
snapshot is replaced synchronously, never across an `await`.

`stream()` returns an iterator whose `model` and `fallback` say which model is being (or was)
read from; they are final once the first chunk has arrived.
"""

import math
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from dataclasses import dataclass

import anyio
import structlog

from gateway.api.schemas import ChatCompletionRequest
from gateway.config import Settings
from gateway.metrics import prom
from gateway.providers.base import (
    BreakerOpenError,
    ChatChunk,
    ChatResult,
    ModelProvider,
    ProviderError,
    ProviderTimeoutError,
)
from gateway.providers.breaker import (
    MIN_RETRY_AFTER_S,
    Breaker,
    BreakerConfig,
    BreakerState,
    Outcome,
    Permit,
    admit,
    closed_breaker,
    observed_state,
    record,
)
from gateway.providers.models import ModelRoute

logger = structlog.get_logger(__name__)

__all__ = ["BreakerOpenError", "ModelRouter", "RoutedResult", "RoutedStream", "breaker_config"]


def breaker_config(settings: Settings) -> BreakerConfig:
    return BreakerConfig(
        window_size=settings.breaker_window,
        min_calls=settings.breaker_min_calls,
        failure_ratio=settings.breaker_failure_ratio,
        consecutive_timeouts=settings.breaker_consecutive_timeouts,
        base_cooldown_s=settings.breaker_cooldown_s,
        max_cooldown_s=settings.breaker_max_cooldown_s,
        probe_lease_s=settings.breaker_probe_lease_s,
    )


def outcome_of(exc: BaseException) -> Outcome:
    if isinstance(exc, ProviderError) and not exc.counts_as_failure:
        return Outcome.IGNORED
    if isinstance(exc, ProviderTimeoutError):
        return Outcome.TIMEOUT
    if isinstance(exc, ProviderError):
        return Outcome.FAILURE
    return Outcome.IGNORED  # a client 4xx, overload, cancellation or a bug: not the model's fault


@dataclass(frozen=True)
class RoutedResult:
    result: ChatResult
    model: str  # the model that answered
    fallback: bool  # True when that is not the route's primary


class _Cell:
    """The current breaker snapshot of one model."""

    def __init__(self, config: BreakerConfig) -> None:
        self.breaker: Breaker = closed_breaker(config)


class ModelRouter:
    def __init__(
        self,
        provider: ModelProvider,
        config: BreakerConfig,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._provider = provider
        self._config = config
        self._clock = clock
        self._cells: dict[str, _Cell] = {}

    def state(self, model: str) -> BreakerState:
        cell = self._cells.get(model)
        if cell is None:
            return BreakerState.CLOSED
        return observed_state(cell.breaker, self._config, self._clock())

    def _admissions(self, route: ModelRoute, waits: list[float]) -> Iterator[tuple[str, Permit]]:
        """Each usable model in order. Lazy: the fallback's breaker is asked only after the
        primary has failed. A rejected model adds its wait to `waits`."""
        for model in (route.primary, route.fallback):
            if model is None:
                continue
            cell = self._cells.setdefault(model, _Cell(self._config))
            cell.breaker, admission = admit(cell.breaker, self._config, self._clock())
            if admission.permit is None:
                waits.append(admission.retry_after_s or MIN_RETRY_AFTER_S)
                continue
            if model != route.primary:
                prom.record_fallback()  # a call sent to the fallback (primary failed or open)
            yield model, admission.permit

    def _report(self, model: str, permit: Permit, outcome: Outcome) -> None:
        cell = self._cells[model]
        cell.breaker = record(cell.breaker, self._config, permit, outcome, self._clock())

    def _no_model(self, last_error: ProviderError | None, waits: list[float]) -> ProviderError:
        if last_error is not None:
            return last_error
        return BreakerOpenError(min(waits) if waits else MIN_RETRY_AFTER_S)

    async def chat(self, request: ChatCompletionRequest, route: ModelRoute) -> RoutedResult:
        waits: list[float] = []
        last_error: ProviderError | None = None
        for model, permit in self._admissions(route, waits):
            outcome = Outcome.IGNORED
            try:
                result = await self._provider.chat(request, model)
                outcome = Outcome.SUCCESS
                return RoutedResult(result, model, fallback=model != route.primary)
            except ProviderError as exc:
                outcome = outcome_of(exc)
                if not exc.counts_as_failure:
                    raise
                last_error = exc
                _log_fallback(route, model)
            finally:
                self._report(model, permit, outcome)
        raise self._no_model(last_error, waits)

    def stream(self, request: ChatCompletionRequest, route: ModelRoute) -> "RoutedStream":
        return RoutedStream(self, request, route)


def _log_fallback(route: ModelRoute, failed: str) -> None:
    if route.fallback is not None and failed == route.primary:
        logger.warning("route_fallback", failed_model=failed, fallback_model=route.fallback)


class RoutedStream:
    """Async iterator over the chunks of the first model that starts answering."""

    def __init__(
        self, router: ModelRouter, request: ChatCompletionRequest, route: ModelRoute
    ) -> None:
        self.model = route.primary
        self.fallback = False
        self._router = router
        self._route = route
        self._gen: AsyncGenerator[ChatChunk] = self._run(request)

    def __aiter__(self) -> AsyncIterator[ChatChunk]:
        return self

    async def __anext__(self) -> ChatChunk:
        return await self._gen.__anext__()

    async def aclose(self) -> None:
        await self._gen.aclose()

    async def _run(self, request: ChatCompletionRequest) -> AsyncGenerator[ChatChunk]:
        router, route = self._router, self._route
        waits: list[float] = []
        last_error: ProviderError | None = None
        for model, permit in router._admissions(route, waits):  # noqa: SLF001
            self.model, self.fallback = model, model != route.primary
            outcome = Outcome.IGNORED
            started = False
            upstream: AsyncIterator[ChatChunk] | None = None
            try:
                upstream = router._provider.stream_chat(request, model)  # noqa: SLF001
                async for chunk in upstream:
                    started = True
                    yield chunk
                outcome = Outcome.SUCCESS
                return
            except ProviderError as exc:
                outcome = outcome_of(exc)
                if started or not exc.counts_as_failure:
                    raise
                last_error = exc
                _log_fallback(route, model)
            finally:
                router._report(model, permit, outcome)  # noqa: SLF001
                await _close(upstream)
        raise router._no_model(last_error, waits)  # noqa: SLF001


async def _close(upstream: AsyncIterator[ChatChunk] | None) -> None:
    """Close the provider's generator (that closes the httpx stream, so Ollama stops). A
    failing close is logged and must not replace the error already in flight."""
    if not isinstance(upstream, AsyncGenerator):
        return
    try:
        with anyio.CancelScope(shield=True):
            await upstream.aclose()
    except Exception as exc:
        logger.warning("upstream_close_failed", error_class=type(exc).__name__)


def retry_after_seconds(error: BreakerOpenError) -> int:
    """Whole seconds for a `Retry-After` header, at least 1."""
    return max(1, math.ceil(error.retry_after_s))
