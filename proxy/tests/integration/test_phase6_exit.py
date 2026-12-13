"""T6.7, Phase 6 exit (docs/implementation-plan.md): fallback, recovery and shedding over the
whole gateway (real lifespan: Postgres, Redis, Qdrant containers; real Ollama client).

1. Mock primary answers 500 → every request is answered by the fallback; after 10 calls the
   primary's breaker opens and the primary is no longer called; once the primary is healthy
   again and the 30 s cooldown has passed, two probes close the breaker and the primary
   answers. Default thresholds; the router gets a test clock, so no test sleeps or races the
   cooldown.
2. 30 concurrent requests with the default limits (MAX_INFLIGHT=1, MAX_QUEUE=2,
   QUEUE_TIMEOUT_S=6, ADR-020): 1 + 2 = 3 served, 27 rejected quickly with 503 `overloaded` +
   `Retry-After`. The mock holds every model call on a gate until the 27 rejections are in,
   so the split does not depend on arrival timing or machine speed. A warm-up request first
   puts the key and tenant in the Redis caches. The tenant runs with `pii_mode=off`: with PII
   scanning on, the PII queue's per-tenant share (12 of 24, ADR-013) would shed part of a
   30-request burst before admission, which is a different limit than the one under test.
3. Real Ollama with a nonexistent primary: Ollama answers 404 (model not found), which counts
   against the primary (its breaker opens after 10 calls), and qwen2.5:0.5b answers.
   Skipped when Ollama or that model is not available (e.g. in CI).
"""

import asyncio
import os
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.providers.breaker import BreakerState
from gateway.providers.router import ModelRouter, breaker_config
from tests.fakes.mock_ollama import Script
from tests.integration.test_phase5_isolation import ANSWER_CHUNKS, Stack, Tenant, chat, running

pytestmark = [
    pytest.mark.integration,
    pytest.mark.filterwarnings("ignore::DeprecationWarning"),
]

PRIMARY = "gemma2:2b"  # Settings defaults
FALLBACK = "qwen2.5:0.5b"
COOLDOWN_S = 30.0  # BREAKER_COOLDOWN_S default
OPENS_AFTER = 10  # BREAKER_MIN_CALLS at 100% failures
CONCURRENT = 30
SERVED = 1 + 2  # MAX_INFLIGHT + MAX_QUEUE (ADR-020)
REJECT_WITHIN_S = 1.0  # AT-6
GATE_WAIT_S = 5.0  # all rejections must be in well before QUEUE_TIMEOUT_S
OLLAMA_URL = os.environ.get("EXIT_OLLAMA_URL", "http://localhost:11434")
MISSING_PRIMARY = "no-such-model:1b"


async def post(stack: Stack, tenant: Tenant, content: str, **extra: Any) -> httpx.Response:
    return await stack.http.post(
        "/v1/chat/completions",
        json=chat(content, cache="bypass", **extra),
        headers=tenant.auth,
    )


def called_models(stack: Stack, since: int) -> list[str]:
    return [request["model"] for request in stack.mock.chat_requests[since:]]


# --- 1. Mock primary 500 → fallback → recovery ------------------------------------------


@dataclass
class Clock:
    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def breaker_stack(
    engine: AsyncEngine, database_url: str, redis_url: str, qdrant_url: str
) -> AsyncIterator[Stack]:
    failing = Script(chunks=ANSWER_CHUNKS, failure="http_500", fail_models=frozenset({PRIMARY}))
    async with running(database_url, redis_url, qdrant_url, script=failing) as stack:
        yield stack


async def test_primary_500_falls_back_opens_the_breaker_and_recovers(
    breaker_stack: Stack,
) -> None:
    stack = breaker_stack
    clock = Clock()
    state = stack.app.state  # app_state.router reuses this one: same config, test clock
    state.router = ModelRouter(state.provider, breaker_config(state.settings), clock=clock)
    tenant = await stack.tenant("exit6-breaker")

    for i in range(OPENS_AFTER):
        response = await post(stack, tenant, f"failing primary {i}")
        assert response.status_code == 200, response.text
        assert response.headers["x-model-used"] == FALLBACK
        assert response.json()["model"] == FALLBACK
    assert called_models(stack, 0) == [PRIMARY, FALLBACK] * OPENS_AFTER
    assert state.router.state(PRIMARY) is BreakerState.OPEN

    seen = len(stack.mock.chat_requests)
    stack.mock.script = Script(chunks=ANSWER_CHUNKS)  # the primary is healthy again
    clock.now += COOLDOWN_S - 1
    skipped = await post(stack, tenant, "breaker open")
    assert skipped.status_code == 200 and skipped.headers["x-model-used"] == FALLBACK
    assert called_models(stack, seen) == [FALLBACK]  # still open: the primary is not called

    clock.now += 1
    seen = len(stack.mock.chat_requests)
    recovered = [await post(stack, tenant, f"recovered {i}") for i in range(3)]

    assert [r.headers["x-model-used"] for r in recovered] == [PRIMARY] * 3
    assert called_models(stack, seen) == [PRIMARY] * 3  # 2 probes, then closed
    assert state.router.state(PRIMARY) is BreakerState.CLOSED


# --- 2. 30 concurrent with limits 1/2 → 3 served, 27 rejected quickly --------------------


@pytest.fixture
async def gated_stack(
    engine: AsyncEngine, database_url: str, redis_url: str, qdrant_url: str
) -> AsyncIterator[Stack]:
    async with running(database_url, redis_url, qdrant_url) as stack:
        yield stack


async def test_thirty_concurrent_requests_fill_the_slot_and_queue_and_shed_the_rest(
    gated_stack: Stack,
) -> None:
    stack = gated_stack
    tenant = await stack.tenant("exit6-overload", pii_mode="off")
    assert (await post(stack, tenant, "warm up")).status_code == 200  # key + tenant cached
    stack.mock.gate = gate = asyncio.Event()  # the model stays busy until released
    rejections = 0
    all_rejected = asyncio.Event()

    async def timed(i: int) -> tuple[httpx.Response, float]:
        nonlocal rejections
        started = time.monotonic()
        response = await post(stack, tenant, f"burst request {i}")
        elapsed = time.monotonic() - started
        if response.status_code != 200:
            rejections += 1
            if rejections == CONCURRENT - SERVED:
                all_rejected.set()
        return response, elapsed

    burst = asyncio.gather(*(timed(i) for i in range(CONCURRENT)))
    await asyncio.wait_for(all_rejected.wait(), GATE_WAIT_S)
    # The burst passed the early check before anyone reached the queue; its refusals at the
    # queue armed it (ADR-020), so with the queue still full the next request is refused
    # before its key is checked: a bad key gets 503, not 401.
    early = await stack.http.post(
        "/v1/chat/completions",
        json=chat("one more", cache="bypass"),
        headers={"Authorization": "Bearer sk-not-a-real-key"},
    )
    gate.set()
    results = await burst

    served = [r for r, _ in results if r.status_code == 200]
    rejected = [(r, s) for r, s in results if r.status_code != 200]
    print(  # noqa: T201 - the exit numbers are recorded in progress.md
        f"\nT6.7 overload: {len(served)} served, {len(rejected)} rejected, "
        f"slowest rejection {max(s for _, s in rejected) * 1000:.0f} ms; "
        f"rejections ms {sorted(round(s * 1000) for _, s in rejected)}"
    )
    assert len(served) == SERVED
    assert len(rejected) == CONCURRENT - SERVED
    for response, seconds in rejected:
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "overloaded"
        assert int(response.headers["retry-after"]) >= 1
        assert seconds < REJECT_WITHIN_S
    assert len(stack.mock.chat_requests) == 1 + SERVED  # warm-up + served; shed never sent
    assert early.status_code == 503
    assert early.json()["error"]["code"] == "overloaded"


# --- 3. Real Ollama, nonexistent primary → qwen2.5:0.5b ---------------------------------


@pytest.fixture
async def real_stack(
    engine: AsyncEngine, database_url: str, redis_url: str, qdrant_url: str
) -> AsyncIterator[Stack]:
    async with httpx.AsyncClient(base_url=OLLAMA_URL, timeout=60) as ollama:
        try:
            tags = (await ollama.get("/api/tags", timeout=2)).json()
        except (httpx.HTTPError, ValueError):
            tags = {}
        if not any(m.get("name") == FALLBACK for m in tags.get("models", [])):
            pytest.skip(f"{FALLBACK} not available at {OLLAMA_URL}")
        warm = await ollama.post(  # load the model
            "/api/generate", json={"model": FALLBACK, "prompt": "hi", "options": {"num_predict": 1}}
        )
        assert warm.status_code == 200, warm.text
    async with running(
        database_url,
        redis_url,
        qdrant_url,
        ollama_base_url=OLLAMA_URL,
        primary_model=MISSING_PRIMARY,
    ) as stack:
        yield stack


async def test_a_nonexistent_primary_on_real_ollama_routes_to_the_fallback(
    real_stack: Stack,
) -> None:
    tenant = await real_stack.tenant("exit6-real", pii_mode="off")

    answers = [await post(real_stack, tenant, f"Say hello {i}.", max_tokens=4) for i in range(10)]
    stream = await post(real_stack, tenant, "Say hi.", max_tokens=8, stream=True)

    for answer in answers:
        assert answer.status_code == 200, answer.text
        assert answer.headers["x-model-used"] == FALLBACK
        assert answer.json()["model"] == FALLBACK
    assert answers[0].json()["choices"][0]["message"]["content"].strip()
    # the 404s counted against the primary: 10 of 10 failed, so its breaker is open
    assert real_stack.app.state.router.state(MISSING_PRIMARY) is BreakerState.OPEN
    assert stream.status_code == 200 and stream.headers["x-model-used"] == FALLBACK
    assert f'"model":"{FALLBACK}"' in stream.text.replace(" ", "")
    assert stream.text.rstrip().endswith("data: [DONE]")
