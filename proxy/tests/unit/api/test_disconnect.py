"""T1.7: a client disconnect cancels and closes the upstream stream (FM-8, AT-5).

Drives the app as raw ASGI so the test controls exactly when `http.disconnect` arrives.
Uvicorn advertises ASGI spec 2.3, so Starlette learns of the disconnect from `receive`.
"""

import asyncio
import json
from typing import Any

import fakeredis
import pytest
import structlog

import gateway.api.upstream as upstream_module
from gateway.api.relay import Relay, client_gone, watch_disconnect
from gateway.api.schemas import ChatCompletionRequest
from gateway.cache.exact import ExactCache
from gateway.config import Settings
from gateway.main import create_app
from gateway.providers.base import ChatResult
from tests.fakes.auth import AUTH_HEADERS, make_authenticator
from tests.fakes.guards import make_guards
from tests.fakes.ratelimit import RecordingLimiter, make_rate_gate
from tests.unit.api.fake_provider import FakeProvider, Sleep, chunk, usage_chunk
from tests.unit.api.log_helpers import events_of

RELEASE_DEADLINE_S = 1.0  # T1.9 exit: 0 open upstream streams within 1 s of a disconnect
STALL = Sleep(30)  # upstream that would hold the stream open far past the deadline
BODY = {"model": "default", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
to_err = upstream_module.to_gateway_error


def settings() -> Settings:
    return Settings(_env_file=None, primary_model="primary-x", fallback_model="fallback-y")  # type: ignore[call-arg]


class Client:
    """Minimal ASGI client: disconnects after `disconnect_after` non-empty body messages."""

    def __init__(
        self,
        disconnect_after: int,
        *,
        block_send_after_disconnect: bool = False,
        body: dict[str, Any] | None = None,
    ):
        self.disconnect_after = disconnect_after
        self.body = body or BODY
        self.block_send = block_send_after_disconnect
        self.disconnected = asyncio.Event()
        self.bodies: list[bytes] = []
        self.status: int | None = None
        self._request_sent = False

    async def receive(self) -> dict[str, Any]:
        if not self._request_sent:
            self._request_sent = True
            payload = json.dumps(self.body).encode()
            return {"type": "http.request", "body": payload, "more_body": False}
        if len(self.bodies) >= self.disconnect_after:
            self.disconnected.set()  # disconnect_after=0: gone before any response byte
        await self.disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message.get("body"):
            if self.disconnected.is_set() and self.block_send:
                await asyncio.Event().wait()  # a dead socket that never accepts the write
            self.bodies.append(message["body"])
        if len(self.bodies) >= self.disconnect_after:
            self.disconnected.set()

    def text(self) -> str:
        return b"".join(self.bodies).decode()


async def run(
    provider: FakeProvider,
    client: Client,
    spec_version: str = "2.3",
    limiter: RecordingLimiter | None = None,
    exact_cache: ExactCache | None = None,
) -> list[dict[str, Any]]:
    """Run one request; returns its logs (captured after create_app reconfigures structlog)."""
    app = create_app(
        settings(),
        provider=provider,
        authenticator=make_authenticator(),
        rate_gate=make_rate_gate(limiter),
        guards=make_guards(),
        exact_cache=exact_cache,
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"host", b"gw"),
            (b"authorization", AUTH_HEADERS["Authorization"].encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("gw", 80),
        "state": {},
    }
    with structlog.testing.capture_logs() as logs:
        await asyncio.wait_for(app(scope, client.receive, client.send), RELEASE_DEADLINE_S)
    return logs


@pytest.fixture
def fast_keepalive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upstream_module, "KEEPALIVE_INTERVAL_S", 0.05)


@pytest.mark.usefixtures("fast_keepalive")
async def test_disconnect_mid_stream_closes_a_stalled_upstream() -> None:
    provider = FakeProvider(script=[chunk("Hel"), STALL, chunk("lo", finish="stop")])
    client = Client(disconnect_after=1)

    await run(provider, client)

    assert provider.closed
    assert "Hel" in client.text() and "[DONE]" not in client.text()


@pytest.mark.usefixtures("fast_keepalive")
async def test_disconnect_during_keepalive_wait_cancels_the_first_chunk_read() -> None:
    provider = FakeProvider(script=[STALL, chunk("Hel", finish="stop")])
    client = Client(disconnect_after=1)

    await run(provider, client)

    assert provider.closed
    assert client.text().startswith(": keep-alive")


async def test_disconnect_before_the_response_starts_closes_the_upstream_within_a_second() -> None:
    # Real 15 s keep-alive window: the handler must notice the disconnect itself,
    # because Starlette only listens for it once the response has started.
    provider = FakeProvider(script=[STALL, chunk("Hel", finish="stop")])
    client = Client(disconnect_after=0)

    logs = await run(provider, client)

    assert provider.closed
    assert client.status in (None, upstream_module.CLIENT_CLOSED_REQUEST)
    assert events_of(logs) == ["client_disconnected"]


async def test_disconnect_during_a_non_stream_request_cancels_the_upstream_call() -> None:
    provider = FakeProvider(chat_delay_s=30)
    client = Client(disconnect_after=0, body={**BODY, "stream": False})

    logs = await run(provider, client)

    assert provider.chat_cancelled
    assert events_of(logs) == ["client_disconnected"]


async def test_non_stream_without_disconnect_still_returns_the_answer() -> None:
    provider = FakeProvider(result=ChatResult("x", "m", "Hello", "stop", None), chat_delay_s=0.05)
    client = Client(disconnect_after=99, body={**BODY, "stream": False})

    await run(provider, client)

    answer = json.loads(client.text())["choices"][0]["message"]["content"]
    assert client.status == 200 and answer == "Hello"


@pytest.mark.usefixtures("fast_keepalive")
async def test_disconnect_while_relay_is_parked_at_yield_closes_the_upstream() -> None:
    # The write of the second event never completes: the relay generator sits at `yield`
    # and the provider generator at its own `yield`; only an explicit close releases them.
    provider = FakeProvider(script=[chunk("a"), chunk("b"), chunk("c"), STALL])
    client = Client(disconnect_after=1, block_send_after_disconnect=True)

    await run(provider, client)

    assert provider.closed


@pytest.mark.usefixtures("fast_keepalive")
async def test_disconnect_is_logged_once_and_completion_is_not() -> None:
    disconnected = await run(FakeProvider(script=[chunk("Hel"), STALL]), Client(disconnect_after=1))
    completed = await run(FakeProvider(script=[chunk("Hel", finish="stop")]), Client(99))

    assert events_of(disconnected) == ["client_disconnected"]
    assert events_of(completed) == []


async def test_cancelling_the_first_chunk_wait_releases_the_upstream() -> None:
    provider = FakeProvider(script=[STALL, chunk("Hel")])
    relay = Relay(provider.stream_chat(ChatCompletionRequest.model_validate(BODY), "m"), to_err)
    waiter = asyncio.ensure_future(relay.wait_first(timeout_s=30))
    await asyncio.sleep(0.01)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert provider.closed and relay.first.cancelled()


async def test_release_after_the_first_chunk_closes_the_upstream_and_is_idempotent() -> None:
    provider = FakeProvider(script=[chunk("Hel"), chunk("lo", finish="stop")])
    relay = Relay(provider.stream_chat(ChatCompletionRequest.model_validate(BODY), "m"), to_err)
    await relay.wait_first(timeout_s=1)  # the generator is now parked at its first yield

    await relay.release()
    await relay.release()

    assert provider.closed


async def test_watcher_counts_only_a_real_disconnect() -> None:
    async def receive_disconnect() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def receive_extra_body() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def receive_failing() -> dict[str, Any]:
        raise RuntimeError("server bug")

    watchers = [
        watch_disconnect(r) for r in (receive_disconnect, receive_extra_body, receive_failing)
    ]
    await asyncio.wait(watchers)

    assert [client_gone(w) for w in watchers] == [True, False, False]


async def test_non_stream_waits_on_when_the_watch_ends_without_a_disconnect() -> None:
    provider = FakeProvider(result=ChatResult("x", "m", "Hello", "stop", None), chat_delay_s=0.1)

    class ExtraMessageClient(Client):
        async def receive(self) -> dict[str, Any]:
            if self._request_sent:
                return {"type": "http.request", "body": b"", "more_body": False}
            return await super().receive()

    client = ExtraMessageClient(disconnect_after=99, body={**BODY, "stream": False})

    logs = await run(provider, client)

    assert client.status == 200 and "Hello" in client.text()
    assert events_of(logs) == []


@pytest.mark.usefixtures("fast_keepalive")
async def test_spec_2_4_server_reporting_disconnect_via_send_is_handled_quietly() -> None:
    class DeadSocketClient(Client):
        async def send(self, message: dict[str, Any]) -> None:
            if self.disconnected.is_set() and message.get("body"):
                raise OSError("connection reset")
            await super().send(message)

    provider = FakeProvider(script=[chunk("a"), Sleep(0.05), chunk("b"), STALL])
    client = DeadSocketClient(disconnect_after=1)

    logs = await run(provider, client, spec_version="2.4")

    assert provider.closed
    assert events_of(logs) == ["client_disconnected"]


# ---------- budget settlement on disconnect (T2.10, design step 14) ----------

PROMPT_ESTIMATE = 1  # "hi"


def settled(limiter: RecordingLimiter) -> list[int]:
    return [actual for _, actual in limiter.settled]


async def test_non_stream_disconnect_charges_the_prompt_estimate() -> None:
    limiter = RecordingLimiter()
    client = Client(disconnect_after=0, body={**BODY, "stream": False})

    await run(FakeProvider(chat_delay_s=30), client, limiter=limiter)

    assert settled(limiter) == [PROMPT_ESTIMATE]


async def test_stream_disconnect_before_the_first_chunk_charges_the_prompt_estimate() -> None:
    limiter = RecordingLimiter()

    await run(FakeProvider(script=[STALL]), Client(disconnect_after=0), limiter=limiter)

    assert settled(limiter) == [PROMPT_ESTIMATE]


@pytest.mark.usefixtures("fast_keepalive")
async def test_mid_stream_disconnect_charges_what_was_relayed() -> None:
    limiter = RecordingLimiter()
    provider = FakeProvider(script=[chunk("Hel"), STALL])

    await run(provider, Client(disconnect_after=1), limiter=limiter)

    assert settled(limiter) == [PROMPT_ESTIMATE + 1]  # "Hel" → 1 token


@pytest.mark.usefixtures("fast_keepalive")
async def test_slow_settlement_runs_after_the_upstream_is_closed() -> None:
    """FM-8: a slow Redis may delay the tail of the response, never the upstream close."""
    provider = FakeProvider(script=[chunk("Hel"), STALL])
    closed_when_settling: list[bool] = []

    class Observing(RecordingLimiter):
        async def reconcile(self, reservation: Any, actual: int) -> None:
            closed_when_settling.append(provider.closed)
            await super().reconcile(reservation, actual)

    limiter = Observing(reconcile_delay_s=0.5)
    await run(provider, Client(disconnect_after=1), limiter=limiter)

    assert closed_when_settling == [True]


CACHEABLE = {
    "model": "default",
    "messages": [{"role": "user", "content": "What is the capital of France?"}],
    "temperature": 0,
    "stream": True,
}


def cached_entries(server: fakeredis.FakeServer) -> list[str]:
    return list(fakeredis.FakeRedis(server=server, decode_responses=True).keys("exact:*"))


async def test_a_mid_stream_disconnect_is_never_cached() -> None:
    server = fakeredis.FakeServer()
    cache = ExactCache(fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
    script = [chunk("The capital "), Sleep(0.2), chunk("is Paris.", finish="stop"), usage_chunk()]

    await run(FakeProvider(script=script), Client(1, body=CACHEABLE), exact_cache=cache)

    assert cached_entries(server) == []


async def test_the_same_stream_read_to_the_end_is_cached() -> None:
    server = fakeredis.FakeServer()
    cache = ExactCache(fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
    script = [chunk("The capital "), Sleep(0.05), chunk("is Paris.", finish="stop"), usage_chunk()]

    await run(FakeProvider(script=script), Client(10_000, body=CACHEABLE), exact_cache=cache)

    assert len(cached_entries(server)) == 1
