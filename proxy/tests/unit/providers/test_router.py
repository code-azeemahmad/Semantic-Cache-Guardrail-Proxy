"""T6.2: primary/fallback routing with one breaker per model (`providers/router.py`).

A scripted provider answers per model; the clock is a plain float. Fallback happens only
before the first chunk reaches the caller (docs/design.md section 6).
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import pytest

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import (
    ChatChunk,
    ChatResult,
    ProviderConnectionError,
    ProviderError,
    ProviderHTTPError,
    ProviderStreamError,
    ProviderTimeoutError,
    Usage,
)
from gateway.providers.breaker import BreakerConfig, BreakerState
from gateway.providers.models import ModelRoute
from gateway.providers.router import BreakerOpenError, ModelRouter

PRIMARY, FALLBACK = "primary-x", "fallback-y"
DEFAULT = ModelRoute("default", PRIMARY, FALLBACK)
PINNED = ModelRoute(PRIMARY, PRIMARY, None)
REQUEST = ChatCompletionRequest.model_validate(
    {"model": "default", "messages": [{"role": "user", "content": "hi"}]}
)
CFG = BreakerConfig()


def chunk(text: str, model: str) -> ChatChunk:
    return {"id": "c", "model": model, "choices": [{"delta": {"content": text}}]}


@dataclass
class Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


@dataclass
class Scripted:
    """Per model: a list of chunks and exceptions (an exception is raised when reached)."""

    scripts: dict[str, list[object]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    hang: set[str] = field(default_factory=set)

    async def stream_chat(
        self, request: ChatCompletionRequest, model: str
    ) -> AsyncIterator[ChatChunk]:
        self.calls.append(model)
        try:
            if model in self.hang:
                await asyncio.sleep(3600)
            for item in self.scripts.get(model, [chunk("ok", model)]):
                if isinstance(item, Exception):
                    raise item
                yield item  # type: ignore[misc]
        finally:
            self.closed.append(model)

    async def chat(self, request: ChatCompletionRequest, model: str) -> ChatResult:
        self.calls.append(model)
        if model in self.hang:
            await asyncio.sleep(3600)
        for item in self.scripts.get(model, []):
            if isinstance(item, Exception):
                raise item
        return ChatResult("c", model, f"from {model}", "stop", Usage(1, 1))

    async def health_check(self) -> bool:
        return True


def make(provider: Scripted, clock: Clock | None = None) -> tuple[ModelRouter, Clock]:
    clock = clock or Clock()
    return ModelRouter(provider, CFG, clock), clock


def fail(model: str) -> dict[str, list[object]]:
    return {model: [ProviderConnectionError("down")]}


async def drain(router: ModelRouter, route: ModelRoute = DEFAULT) -> tuple[list[str], str, bool]:
    stream = router.stream(REQUEST, route)
    texts = [c["choices"][0]["delta"]["content"] async for c in stream]
    return texts, stream.model, stream.fallback


async def trip(router: ModelRouter, model: str = PRIMARY) -> None:
    """Open `model`'s breaker with three timeouts, calling the router as a client would."""
    provider = router._provider  # noqa: SLF001
    assert isinstance(provider, Scripted)
    provider.scripts[model] = [ProviderTimeoutError("slow")]
    for _ in range(3):
        with pytest.raises(ProviderError):
            await router.chat(
                REQUEST, PINNED if model == PRIMARY else ModelRoute(model, model, None)
            )
    provider.scripts.pop(model)
    assert router.state(model) is BreakerState.OPEN


class TestChat:
    async def test_primary_answers(self) -> None:
        router, _ = make(Scripted())
        routed = await router.chat(REQUEST, DEFAULT)
        assert (routed.model, routed.fallback, routed.result.content) == (
            PRIMARY,
            False,
            f"from {PRIMARY}",
        )

    @pytest.mark.parametrize(
        "error",
        [
            ProviderConnectionError("x"),
            ProviderTimeoutError("x"),
            ProviderHTTPError(500),
            ProviderHTTPError(404),  # model missing on the server
            ProviderStreamError("x"),
        ],
    )
    async def test_primary_failure_falls_back(self, error: ProviderError) -> None:
        provider = Scripted({PRIMARY: [error]})
        router, _ = make(provider)
        routed = await router.chat(REQUEST, DEFAULT)
        assert (routed.model, routed.fallback) == (FALLBACK, True)
        assert provider.calls == [PRIMARY, FALLBACK]

    @pytest.mark.parametrize("error", [ProviderHTTPError(400), ProviderHTTPError(503)])
    async def test_non_failures_do_not_fall_back(self, error: ProviderHTTPError) -> None:
        provider = Scripted({PRIMARY: [error]})
        router, _ = make(provider)
        with pytest.raises(ProviderHTTPError):
            await router.chat(REQUEST, DEFAULT)
        assert provider.calls == [PRIMARY]

    async def test_pinned_route_never_uses_the_fallback(self) -> None:
        provider = Scripted(fail(PRIMARY))
        router, _ = make(provider)
        with pytest.raises(ProviderConnectionError):
            await router.chat(REQUEST, PINNED)
        assert provider.calls == [PRIMARY]

    async def test_both_failing_raises_the_fallbacks_error(self) -> None:
        provider = Scripted(
            {PRIMARY: [ProviderConnectionError("a")], FALLBACK: [ProviderHTTPError(502)]}
        )
        router, _ = make(provider)
        with pytest.raises(ProviderHTTPError):
            await router.chat(REQUEST, DEFAULT)

    async def test_open_primary_goes_straight_to_the_fallback_then_recovers(self) -> None:
        provider = Scripted()
        router, clock = make(provider)
        await trip(router)
        provider.calls.clear()
        routed = await router.chat(REQUEST, DEFAULT)
        assert (routed.model, provider.calls) == (FALLBACK, [FALLBACK])
        clock.now = 30.0  # cooldown over: one probe, then a second probe closes it
        for _ in range(2):
            assert (await router.chat(REQUEST, DEFAULT)).model == PRIMARY
        assert router.state(PRIMARY) is BreakerState.CLOSED
        assert (await router.chat(REQUEST, DEFAULT)).model == PRIMARY

    async def test_failed_probe_serves_from_the_fallback(self) -> None:
        provider = Scripted()
        router, clock = make(provider)
        await trip(router)
        clock.now = 30.0
        provider.scripts[PRIMARY] = [ProviderConnectionError("still down")]
        routed = await router.chat(REQUEST, DEFAULT)
        assert (routed.model, routed.fallback) == (FALLBACK, True)
        assert router.state(PRIMARY) is BreakerState.OPEN

    async def test_both_open_raises_with_the_shortest_wait(self) -> None:
        provider = Scripted()
        router, clock = make(provider)
        await trip(router)
        clock.now = 10.0
        await trip(router, FALLBACK)  # opens at t=10, cooldown to t=40; primary reopens at t=30
        provider.calls.clear()
        clock.now = 12.0
        with pytest.raises(BreakerOpenError) as caught:
            await router.chat(REQUEST, DEFAULT)
        assert caught.value.retry_after_s == pytest.approx(18.0)
        assert provider.calls == []

    async def test_pinned_open_raises_breaker_open(self) -> None:
        router, _ = make(Scripted())
        await trip(router)
        with pytest.raises(BreakerOpenError):
            await router.chat(REQUEST, PINNED)

    async def test_cancelled_call_frees_the_probe_slot(self) -> None:
        provider = Scripted()
        router, clock = make(provider)
        await trip(router)
        clock.now = 30.0
        provider.hang.add(PRIMARY)
        task = asyncio.ensure_future(router.chat(REQUEST, PINNED))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        provider.hang.clear()
        assert (await router.chat(REQUEST, PINNED)).model == PRIMARY  # slot was freed


class TestStream:
    async def test_primary_streams(self) -> None:
        provider = Scripted({PRIMARY: [chunk("a", PRIMARY), chunk("b", PRIMARY)]})
        router, _ = make(provider)
        assert await drain(router) == (["a", "b"], PRIMARY, False)
        assert provider.closed == [PRIMARY]

    async def test_failure_before_first_chunk_falls_back_without_splicing(self) -> None:
        provider = Scripted(
            {PRIMARY: [ProviderConnectionError("x")], FALLBACK: [chunk("f", FALLBACK)]}
        )
        router, _ = make(provider)
        assert await drain(router) == (["f"], FALLBACK, True)
        assert provider.closed == [PRIMARY, FALLBACK]

    async def test_failure_after_first_chunk_is_not_retried(self) -> None:
        provider = Scripted({PRIMARY: [chunk("a", PRIMARY), ProviderStreamError("boom")]})
        router, _ = make(provider)
        stream = router.stream(REQUEST, DEFAULT)
        assert (await anext(stream))["choices"][0]["delta"]["content"] == "a"
        with pytest.raises(ProviderStreamError):
            await anext(stream)
        assert provider.calls == [PRIMARY]
        assert (stream.model, stream.fallback) == (PRIMARY, False)

    async def test_non_failure_before_first_chunk_is_not_retried(self) -> None:
        provider = Scripted({PRIMARY: [ProviderHTTPError(503)]})
        router, _ = make(provider)
        with pytest.raises(ProviderHTTPError):
            await drain(router)
        assert provider.calls == [PRIMARY]

    async def test_open_primary_streams_from_the_fallback(self) -> None:
        provider = Scripted()
        router, _ = make(provider)
        await trip(router)
        provider.calls.clear()
        assert await drain(router) == (["ok"], FALLBACK, True)
        assert provider.calls == [FALLBACK]

    async def test_both_open_raises_breaker_open_on_the_first_read(self) -> None:
        router, _ = make(Scripted())
        await trip(router)
        await trip(router, FALLBACK)
        with pytest.raises(BreakerOpenError):
            await drain(router)

    async def test_error_after_failed_primary_and_open_fallback_is_the_primarys(self) -> None:
        provider = Scripted(fail(PRIMARY))
        router, _ = make(provider)
        await trip(router, FALLBACK)
        with pytest.raises(ProviderConnectionError):
            await drain(router)

    async def test_stream_failures_open_the_breaker(self) -> None:
        provider = Scripted(fail(PRIMARY))
        router, _ = make(provider)
        for _ in range(10):
            await drain(router)
        assert router.state(PRIMARY) is BreakerState.OPEN
        provider.calls.clear()
        await drain(router)
        assert provider.calls == [FALLBACK]

    async def test_closing_early_closes_the_provider_stream_and_frees_a_probe(self) -> None:
        provider = Scripted({PRIMARY: [chunk("a", PRIMARY), chunk("b", PRIMARY)]})
        router, clock = make(provider)
        await trip(router)
        clock.now = 30.0
        stream = router.stream(REQUEST, PINNED)
        await anext(stream)
        await stream.aclose()
        assert provider.closed[-1] == PRIMARY
        # the probe slot is free again: a second client can probe at once
        again = router.stream(REQUEST, PINNED)
        await anext(again)
        await again.aclose()

    async def test_cancel_while_waiting_for_the_first_chunk_frees_the_probe(self) -> None:
        provider = Scripted()
        router, clock = make(provider)
        await trip(router)
        clock.now = 30.0
        provider.hang.add(PRIMARY)
        stream = router.stream(REQUEST, PINNED)
        task = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        provider.hang.clear()
        assert (await drain(router, PINNED))[1] == PRIMARY

    async def test_an_empty_stream_ends_cleanly(self) -> None:
        provider = Scripted({PRIMARY: []})
        router, _ = make(provider)
        assert await drain(router) == ([], PRIMARY, False)

    async def test_model_is_the_one_being_tried_before_the_first_chunk(self) -> None:
        router, _ = make(Scripted())
        assert router.stream(REQUEST, DEFAULT).model == PRIMARY


class TestRobustness:
    async def test_a_failing_close_does_not_hide_the_error(self) -> None:
        class BadClose(Scripted):
            async def stream_chat(
                self, request: ChatCompletionRequest, model: str
            ) -> AsyncIterator[ChatChunk]:
                try:
                    raise ProviderHTTPError(400)
                    yield  # pragma: no cover
                finally:
                    raise RuntimeError("close failed")  # noqa: B012

        router, _ = make(BadClose())
        with pytest.raises((ProviderHTTPError, RuntimeError)):
            await drain(router, PINNED)

    async def test_a_provider_that_raises_when_called_frees_the_permit(self) -> None:
        class Sync(Scripted):
            def stream_chat(  # type: ignore[override]
                self, request: ChatCompletionRequest, model: str
            ) -> AsyncIterator[ChatChunk]:
                raise RuntimeError("not a generator")

        router, clock = make(Sync())
        await trip(router)
        clock.now = 30.0
        with pytest.raises(RuntimeError):
            await drain(router, PINNED)
        router._provider = Scripted()  # noqa: SLF001
        assert (await drain(router, PINNED))[1] == PRIMARY  # the probe slot was freed


class TestBreakerOpenError:
    def test_carries_the_wait_and_is_not_a_failure(self) -> None:
        error = BreakerOpenError(12.5)
        assert error.retry_after_s == 12.5
        assert error.counts_as_failure is False
