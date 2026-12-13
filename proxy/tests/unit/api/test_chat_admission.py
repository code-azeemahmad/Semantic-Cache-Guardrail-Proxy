"""T6.3 through the endpoint: MAX_INFLIGHT slots + MAX_QUEUE waiters (design step 9, FM-7).

Shed requests get 503 `overloaded` with `Retry-After` and never reach the model.
"""

import asyncio
import inspect
import time
import uuid
from collections.abc import Callable
from typing import Any

import fakeredis
import httpx
import pytest
from fastapi import FastAPI

from gateway.api.chat import refuse_when_queue_full
from gateway.auth.tenant_state import TenantState
from gateway.cache.exact import ExactCache
from gateway.config import Settings
from gateway.main import create_app
from tests.fakes.auth import (
    AUTH_HEADERS,
    DEFAULT_POLICY,
    TEST_ISSUED,
    TEST_KEY_ID,
    TEST_TENANT_ID,
    InMemoryKeyDirectory,
    InMemoryTenantDirectory,
    make_authenticator,
)
from tests.fakes.guards import make_guards
from tests.fakes.ratelimit import RecordingLimiter, make_rate_gate
from tests.unit.api.fake_provider import FakeProvider, Sleep, chunk, usage_chunk
from tests.unit.api.test_chat_cache import OTHER_HEADERS, OTHER_ISSUED, OTHER_TENANT_ID, result
from tests.unit.api.test_disconnect import Client

URL = "/v1/chat/completions"


def app_for(provider: FakeProvider, exact_cache: ExactCache | None = None, **limits: Any) -> Any:
    keys = InMemoryKeyDirectory()
    keys.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    keys.add(OTHER_ISSUED, OTHER_TENANT_ID, uuid.uuid4())
    state = TenantState(
        status="active",
        cache_ns=1,
        policy=DEFAULT_POLICY.model_copy(update={"rpm": 6000, "burst": 100, "pii_mode": "off"}),
    )
    tenants = InMemoryTenantDirectory()
    tenants.add(TEST_TENANT_ID, state)
    tenants.add(OTHER_TENANT_ID, state)
    config = Settings(  # type: ignore[call-arg]
        _env_file=None, primary_model="primary-x", fallback_model="fallback-y", **limits
    )
    return create_app(
        config,
        provider=provider,
        authenticator=make_authenticator(directory=keys, tenant_directory=tenants),
        rate_gate=make_rate_gate(RecordingLimiter()),
        guards=make_guards(),
        exact_cache=exact_cache,
    )


def body(index: int, **extra: Any) -> dict[str, Any]:
    return {
        "model": "default",
        "messages": [{"role": "user", "content": f"question number {index}"}],
        **extra,
    }


def http(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw", headers=AUTH_HEADERS
    )


async def test_thirty_at_once_with_two_slots_and_sixteen_queue() -> None:
    provider = FakeProvider(result=result(), chat_delay_s=0.02)
    app = app_for(provider, max_inflight=2, max_queue=16)
    async with http(app) as client:
        started = time.monotonic()
        responses = await asyncio.gather(
            *(client.post(URL, json=body(i)) for i in range(30)), return_exceptions=False
        )
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200] * 18 + [503] * 12
    shed = [r for r in responses if r.status_code == 503]
    assert all(r.json()["error"]["code"] == "overloaded" for r in shed)
    assert all(int(r.headers["Retry-After"]) >= 1 for r in shed)
    assert len(provider.calls) == 18  # shed requests never reached the model
    assert time.monotonic() - started < 5


async def test_queue_timeout_gives_503_while_the_model_is_busy() -> None:
    provider = FakeProvider(result=result(), chat_delay_s=0.5)
    app = app_for(provider, max_inflight=1, max_queue=4, queue_timeout_s=0.1)
    async with http(app) as client:
        first = asyncio.ensure_future(client.post(URL, json=body(1)))
        await asyncio.sleep(0.05)
        waited = time.monotonic()
        second = await client.post(URL, json=body(2))
        assert second.status_code == 503
        assert int(second.headers["Retry-After"]) >= 1
        assert time.monotonic() - waited < 0.4
        assert (await first).status_code == 200
    assert len(provider.calls) == 1


async def test_stream_holds_its_slot_until_the_stream_ends() -> None:
    script = [chunk("Hel"), Sleep(0.3), chunk("lo", finish="stop"), usage_chunk()]
    provider = FakeProvider(script=script, result=result())
    app = app_for(provider, max_inflight=1, max_queue=1)
    async with http(app) as client:

        async def stream() -> int:
            async with client.stream("POST", URL, json=body(1, stream=True)) as response:
                await response.aread()
                return response.status_code

        first = asyncio.ensure_future(stream())
        await asyncio.sleep(0.1)  # the first chunk is out; the stream still runs
        queued = asyncio.ensure_future(client.post(URL, json=body(2)))
        await asyncio.sleep(0.05)
        shed = await client.post(URL, json=body(3))
        assert shed.status_code == 503  # one running, one queued: no room
        assert await first == 200
        assert (await queued).status_code == 200  # got the slot when the stream ended
    assert [kind for kind, _ in provider.calls] == ["stream_chat", "chat"]


async def test_a_failed_call_frees_its_slot() -> None:
    provider = FakeProvider(result=RuntimeError("boom"))  # type: ignore[arg-type]
    app = app_for(provider, max_inflight=1, max_queue=1)
    async with http(app) as client:
        for index in range(3):
            assert (await client.post(URL, json=body(index))).status_code == 500
    assert len(provider.calls) == 3


async def test_a_client_that_leaves_while_queued_never_calls_the_model() -> None:
    provider = FakeProvider(result=result(), chat_delay_s=0.3)
    app = app_for(provider, max_inflight=1, max_queue=4)
    gone = Client(disconnect_after=10, body=body(2))  # its disconnect is set by hand below
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": URL,
        "raw_path": URL.encode(),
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
    async with http(app) as client:
        first = asyncio.ensure_future(client.post(URL, json=body(1)))
        await asyncio.sleep(0.05)
        queued = asyncio.ensure_future(app(scope, gone.receive, gone.send))
        await asyncio.sleep(0.05)  # it is waiting for the busy slot
        gone.disconnected.set()
        await asyncio.wait_for(queued, 1)  # returns at once, long before the slot frees
        assert (await first).status_code == 200
        assert (await client.post(URL, json=body(3))).status_code == 200  # no slot leaked
    assert len(provider.calls) == 2  # the one that left never reached the model
    assert gone.status in (None, 499)


async def test_cancelling_admit_as_a_slot_is_handed_over_does_not_leak_it() -> None:
    from types import SimpleNamespace

    from gateway.api.upstream import admit_slot
    from gateway.providers.concurrency import AdmissionLimiter

    gate = AdmissionLimiter(max_inflight=1, max_queue=1, queue_timeout_s=1)

    async def never() -> dict[str, str]:
        await asyncio.Event().wait()
        return {}

    request: Any = SimpleNamespace(receive=never)
    task = asyncio.ensure_future(admit_slot(request, gate))
    await asyncio.sleep(0)  # the slot is won, the task has not resumed yet
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gate.inflight == 0


async def test_the_slot_is_free_before_the_cache_write_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gateway.pipeline.orchestrator as orchestrator

    provider = FakeProvider(script=[chunk("Hi", finish="stop"), usage_chunk()], result=result())
    app = app_for(provider, max_inflight=1, max_queue=1)
    inflight_during_write: list[int] = []

    async def spy(*args: Any, **kwargs: Any) -> None:
        inflight_during_write.append(app.state.limiter.inflight)

    monkeypatch.setattr(orchestrator, "_write", spy)
    async with http(app) as client:
        response = await client.post(URL, json=body(1, stream=True))
    assert response.status_code == 200
    assert inflight_during_write == [0]


@pytest.mark.parametrize("limits", [{"max_inflight": 0}, {"max_queue": 0}, {"queue_timeout_s": 0}])
def test_bad_limits_fail_at_startup(limits: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, **limits)  # type: ignore[call-arg]


# --- ADR-018: refuse before authentication while the queue is full ---------------------------


FILL_DEADLINE_S = 5.0


async def until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + FILL_DEADLINE_S
    while not condition():
        assert time.monotonic() < deadline, "the admission queue did not fill"
        await asyncio.sleep(0.005)


async def fill_queue(
    app: FastAPI, client: httpx.AsyncClient
) -> list[asyncio.Future[httpx.Response]]:
    """One request on the single slot and one waiting (max_inflight=1, max_queue=1). The
    provider must hold its calls on `chat_gate`, so the queue stays full until it is set."""
    running = asyncio.ensure_future(client.post(URL, json=body(1)))
    await until(lambda: getattr(app.state, "limiter", None) is not None)
    await until(lambda: app.state.limiter.inflight == 1)
    queued = asyncio.ensure_future(client.post(URL, json=body(2)))
    await until(lambda: app.state.limiter.waiting == 1)
    return [running, queued]


async def overload(app: FastAPI, client: httpx.AsyncClient) -> list[asyncio.Future[httpx.Response]]:
    """Fill the queue, then send one more request that is refused at the queue itself (step 9,
    past auth): sustained overload, which arms the early refusal (ADR-020)."""
    busy = await fill_queue(app, client)
    at_the_queue = await client.post(URL, json=body(99))
    assert at_the_queue.status_code == 503
    assert app.state.limiter.sustained_overload
    return busy


async def test_under_sustained_overload_a_full_queue_refuses_before_the_key_is_checked() -> None:
    gate = asyncio.Event()
    provider = FakeProvider(result=result(), chat_gate=gate)
    limiter = RecordingLimiter()
    app = app_for(provider, max_inflight=1, max_queue=1)
    app.state.rate_gate = make_rate_gate(limiter)
    async with http(app) as client:
        busy = await overload(app, client)
        admitted = len(limiter.admitted)
        bad_key = await client.post(
            URL, json=body(3), headers={"Authorization": "Bearer sk-not-a-real-key"}
        )
        good_key = await client.post(URL, json=body(4))
        gate.set()
        assert [r.status_code for r in await asyncio.gather(*busy)] == [200, 200]

    for refused in (bad_key, good_key):
        assert refused.status_code == 503  # a bad key too: auth never ran
        assert refused.json()["error"]["code"] == "overloaded"
        assert int(refused.headers["Retry-After"]) >= 1
    assert len(limiter.admitted) == admitted  # no rate-limit token taken for either
    assert len(provider.calls) == 2


async def test_a_full_queue_alone_still_checks_the_key() -> None:
    # ADR-020: a spike that only fills the (3-place) queue is not sustained overload
    gate = asyncio.Event()
    app = app_for(FakeProvider(result=result(), chat_gate=gate), max_inflight=1, max_queue=1)
    async with http(app) as client:
        busy = await fill_queue(app, client)
        bad_key = await client.post(
            URL, json=body(3), headers={"Authorization": "Bearer sk-not-a-real-key"}
        )
        gate.set()
        await asyncio.gather(*busy)
    assert bad_key.status_code == 401


async def test_with_room_in_the_queue_a_bad_key_is_still_401() -> None:
    app = app_for(FakeProvider(result=result()), max_inflight=1, max_queue=1)
    async with http(app) as client:
        response = await client.post(
            URL, json=body(1), headers={"Authorization": "Bearer sk-not-a-real-key"}
        )
    assert response.status_code == 401


async def test_sustained_overload_does_not_gate_the_models_list() -> None:
    gate = asyncio.Event()
    provider = FakeProvider(result=result(), chat_gate=gate)
    app = app_for(provider, max_inflight=1, max_queue=1)
    async with http(app) as client:
        busy = await overload(app, client)
        models = await client.get("/v1/models")
        unauthenticated = await client.get("/v1/models", headers={"Authorization": ""})
        gate.set()
        await asyncio.gather(*busy)
    assert models.status_code == 200
    assert unauthenticated.status_code == 401  # still behind the key


async def test_another_tenants_cache_hit_is_refused_only_under_sustained_overload() -> None:
    # The ADR-018 trade-off as narrowed by ADR-020: while tenant A's calls merely fill the
    # queue, tenant B's L1 hit is served; once a request has been refused at the queue, the
    # early check (before the key is known) refuses B's hit too, until there is room again.
    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)
    provider = FakeProvider(result=result())
    app = app_for(provider, ExactCache(redis), max_inflight=1, max_queue=1)
    cached = body(9, temperature=0)
    async with http(app) as client:
        assert (await client.post(URL, json=cached, headers=OTHER_HEADERS)).headers[
            "x-cache"
        ] == "MISS"
        gate = asyncio.Event()
        provider.chat_gate = gate
        busy = await fill_queue(app, client)  # tenant A
        during_spike = await client.post(URL, json=cached, headers=OTHER_HEADERS)
        assert (await client.post(URL, json=body(99))).status_code == 503  # A, at the queue
        during_overload = await client.post(URL, json=cached, headers=OTHER_HEADERS)
        gate.set()
        await asyncio.gather(*busy)
        after = await client.post(URL, json=cached, headers=OTHER_HEADERS)

    assert during_spike.headers["x-cache"] == "HIT-L1"
    assert during_overload.status_code == 503
    assert during_overload.json()["error"]["code"] == "overloaded"
    assert after.headers["x-cache"] == "HIT-L1"


def test_the_early_check_runs_on_the_event_loop() -> None:
    # FastAPI runs a sync dependency in the threadpool: a thread hop for every request, the
    # refused ones too, and asyncio state read from a worker thread (ADR-018 review)
    assert inspect.iscoroutinefunction(refuse_when_queue_full)
