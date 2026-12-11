"""Streaming relay lifecycle (docs/design.md section 7): first chunk, SSE events, release.

A `Relay` owns the task reading the first upstream chunk and the provider's generator.
`release()` cancels the one and closes the other, shielded from cancellation, and is safe
to call more than once. `RelayResponse` calls it after the response ends for any reason,
including a client disconnect or a body that never started; closing the generator closes
the httpx stream, which makes Ollama stop generating (FM-8).

The shield blocks anyio cancellation (Starlette's disconnect handling). A repeated native
`task.cancel()`, e.g. at the end of uvicorn's graceful-shutdown timeout, can still cut a
release short; the process is exiting then and the sockets close with it.
"""

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

import anyio
import structlog
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from gateway.api import sse
from gateway.api.errors import GatewayError, error_body
from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import ChatChunk, ProviderError, Usage

logger = structlog.get_logger(__name__)

STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
CLIENT_CLOSED_REQUEST = 499  # nginx's convention for a request the client abandoned


class Relay:
    def __init__(
        self,
        upstream: AsyncIterator[ChatChunk],
        to_gateway_error: Callable[[ProviderError], GatewayError],
    ) -> None:
        self._upstream = upstream
        self._to_gateway_error = to_gateway_error
        # Monotonic stamps for TTFT and throughput (metrics only, design section 9).
        self.started_at = time.perf_counter()
        self.first_at: float | None = None  # the first upstream chunk arrived
        self.ended_at: float | None = None  # the upstream ended normally ([DONE] next)
        self.first: asyncio.Future[ChatChunk] = asyncio.ensure_future(anext(upstream))
        # Mark the exception retrieved so asyncio never logs it (its text may hold prompt data).
        self.first.add_done_callback(retrieve_exception)
        self.first.add_done_callback(self._stamp_first)
        self.finished = False  # the final event ([DONE] or an error event) was produced
        # What the client received, for budget settlement (design step 14).
        self.usage: Usage | None = None
        self.text_chars = 0
        self.produced = False  # at least one upstream chunk arrived
        # For the cache write (design step 13). The answer is user-facing text: never log it.
        self._parts: list[str] = []
        self.finish_reason: str | None = None
        self.completed = False  # `[DONE]` was sent and the stream ended normally
        self.client_gone = False  # set by RelayResponse when the client disconnected

    @property
    def answer(self) -> str:
        """The text relayed so far."""
        return "".join(self._parts)

    def first_arrived(self) -> bool:
        """True if the first upstream read returned a chunk."""
        return self.first.done() and not self.first.cancelled() and self.first.exception() is None

    def _stamp_first(self, future: "asyncio.Future[ChatChunk]") -> None:
        if not future.cancelled() and future.exception() is None:
            self.first_at = time.perf_counter()

    def _account(self, chunk: ChatChunk) -> None:
        self.produced = True
        text = sse.chunk_text(chunk)
        self.text_chars += len(text)
        if text:
            self._parts.append(text)
        finish_reason = sse.chunk_finish_reason(chunk)
        if finish_reason is not None:
            self.finish_reason = finish_reason
        usage = sse.chunk_usage(chunk)
        if usage is not None:
            self.usage = usage

    async def wait_first(
        self, timeout_s: float, disconnected: "asyncio.Future[bool] | None" = None
    ) -> bool:
        """Wait up to `timeout_s` for the first chunk, or until `disconnected` resolves.

        Returns True if the client went away. Releases everything if cancelled.
        """
        waiters: set[asyncio.Future[Any]] = {self.first}
        if disconnected is not None:
            waiters.add(disconnected)
        try:
            await asyncio.wait(waiters, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            await self.release()
            raise
        return disconnected is not None and client_gone(disconnected)

    def early_error(self) -> BaseException | None:
        """The failure of the first read, if it already failed (end of stream is not one)."""
        if not self.first.done() or self.first.cancelled():
            return None
        error = self.first.exception()
        return None if isinstance(error, StopAsyncIteration) else error

    async def events(
        self,
        body: ChatCompletionRequest,
        completion_id: str,
        model: str | Callable[[], str],
        request_id: str | None,
        keepalive_s: float,
    ) -> AsyncGenerator[str]:
        """A callable `model` is read per chunk (a fallback may take over during keep-alives)."""
        include_usage = sse.wants_usage(body)
        current = model if callable(model) else (lambda: model)

        def render(chunk: ChatChunk) -> str | None:
            if sse.is_usage_only(chunk) and not include_usage:
                return None
            return sse.format_event(sse.restamp(chunk, completion_id, current()))

        try:
            while not self.first.done():
                done, _ = await asyncio.wait({self.first}, timeout=keepalive_s)
                if not done:
                    yield sse.KEEPALIVE
            try:
                chunk: ChatChunk | None = self.first.result()
            except StopAsyncIteration:
                chunk = None
            while chunk is not None:
                self._account(chunk)
                event = render(chunk)
                if event:
                    yield event
                chunk = await anext(self._upstream, None)
            self.ended_at = time.perf_counter()
            self.finished = True
            yield sse.DONE
            self.completed = True  # resumed after [DONE]: the server asked for more, so sent
        except ProviderError as exc:
            logger.warning("upstream_stream_error", error_class=type(exc).__name__)
            self.finished = True
            yield sse.format_event(error_body(self._to_gateway_error(exc), request_id))
        except Exception as exc:  # a bug mid-stream: still end with an error event, not a cut
            logger.error("stream_internal_error", error_class=type(exc).__name__)
            self.finished = True
            yield sse.format_event(error_body(GatewayError(), request_id))
        finally:
            await self.release()

    async def release(self) -> None:
        """Cancel the first-chunk read and close the upstream generator. Idempotent."""
        with anyio.CancelScope(shield=True):
            if not self.first.done():
                self.first.cancel()
                await asyncio.wait({self.first})
            aclose = getattr(self._upstream, "aclose", None)
            if aclose is not None:
                await aclose()


class RelayResponse(StreamingResponse):
    """SSE response that always releases its relay, however the response ends."""

    def __init__(
        self,
        relay: Relay,
        events: AsyncGenerator[str],
        headers: Mapping[str, str],
        on_finish: Callable[[Relay], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(
            events, media_type="text/event-stream", headers={**STREAM_HEADERS, **headers}
        )
        self._relay = relay
        self._events = events
        self._on_finish = on_finish
        self._client_gone = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def watched_receive() -> Message:
            message = await receive()
            # After the last byte the server reports a disconnect too: that is not a client
            # leaving mid-answer, so it must not veto the cache write.
            if message["type"] == "http.disconnect" and not self._relay.completed:
                self._client_gone = True
            return message

        try:
            await super().__call__(scope, watched_receive, send)
        except (OSError, ClientDisconnect):  # ASGI spec >= 2.4 servers report it via send
            # nobody to answer: not an error for the catch-all; after completion, not a leave
            if not self._relay.completed:
                self._client_gone = True
        finally:
            self._relay.client_gone = self._client_gone
            with anyio.CancelScope(shield=True):
                await self._events.aclose()  # runs the relay's finally if it is parked at yield
                await self._relay.release()  # covers a body that never started
                if self._on_finish is not None:
                    try:
                        await self._on_finish(self._relay)  # e.g. settle the token budget
                    except Exception as exc:  # never skip the disconnect log or leak text
                        logger.error("relay_finish_failed", error_class=type(exc).__name__)
            if self._client_gone and not self._relay.finished:
                logger.info("client_disconnected", status=CLIENT_CLOSED_REQUEST)


def watch_disconnect(receive: Receive) -> "asyncio.Future[bool]":
    """Task that ends when the next ASGI message arrives; True if it was a disconnect.

    Starlette only listens for `http.disconnect` after a streaming response has started,
    so the handler watches for it itself while it waits on the model. The body is already
    read by then, so the next message should be the disconnect; anything else ends the
    watch (False) rather than looping. Cancel the task once it is no longer needed.
    """

    async def next_is_disconnect() -> bool:
        message = await receive()
        return bool(message["type"] == "http.disconnect")

    watcher = asyncio.ensure_future(next_is_disconnect())
    watcher.add_done_callback(retrieve_exception)
    return watcher


def client_gone(watcher: "asyncio.Future[bool]") -> bool:
    """True only if the watcher really saw a disconnect (not cancelled, not failed)."""
    return (
        watcher.done()
        and not watcher.cancelled()
        and watcher.exception() is None
        and watcher.result()
    )


def retrieve_exception(future: "asyncio.Future[Any]") -> None:
    """Done-callback: mark a task's exception retrieved so asyncio never logs its text."""
    if not future.cancelled():
        future.exception()
