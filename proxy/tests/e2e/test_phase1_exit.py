"""T1.9, Phase 1 exit: the OpenAI SDK streams through the gateway against real Ollama.

Needs Ollama at OLLAMA_BASE_URL with the configured models pulled (`make test-e2e`).
The gateway runs in-process on a loopback port; the models are loaded once up front,
because a cold load on the CPU dev laptop takes 30-130 s (docs/tech-stack.md).
The disconnect check against the mock (0 open streams within 1 s) is in
tests/unit/api/test_gateway_over_mock_ollama.py; here a hang-up must free Ollama for
the next request (OLLAMA_NUM_PARALLEL=1, so an abandoned generation would block it).
"""

import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from openai import AsyncOpenAI

from gateway.config import Settings
from gateway.main import create_app
from tests.fakes.auth import TEST_KEY, make_authenticator
from tests.fakes.mock_ollama import serve_app
from tests.fakes.ratelimit import make_rate_gate

pytestmark = pytest.mark.e2e

WARMUP_TIMEOUT_S = 300.0
MESSAGES: Any = [{"role": "user", "content": "Reply with one short sentence about rivers."}]
LONG: Any = [{"role": "user", "content": "Write a 500-word essay about rivers."}]
FREED_WITHIN_S = 15.0  # warm TTFT is ~1.4 s; behind an abandoned 500-word answer it is minutes


@pytest.fixture(scope="module")
def settings() -> Settings:
    resolved = Settings()
    try:
        httpx.get(f"{resolved.ollama_base_url}/api/tags", timeout=5).raise_for_status()
    except httpx.HTTPError:
        pytest.skip(f"no Ollama at {resolved.ollama_base_url}")
    for model in (resolved.primary_model, resolved.fallback_model):
        httpx.post(
            f"{resolved.ollama_base_url}/api/generate",
            json={"model": model, "prompt": "hi", "options": {"num_predict": 1}},
            timeout=WARMUP_TIMEOUT_S,
        ).raise_for_status()
    return resolved


@pytest.fixture
async def sdk(settings: Settings) -> AsyncIterator[AsyncOpenAI]:
    # In-memory key stores: this exit test is about the model path, not Redis/Postgres.
    app = create_app(settings, authenticator=make_authenticator(), rate_gate=make_rate_gate())
    async with serve_app(app, lifespan="on") as url:
        yield AsyncOpenAI(base_url=f"{url}/v1", api_key=TEST_KEY, timeout=120)


async def test_sdk_streams_from_real_ollama(sdk: AsyncOpenAI, settings: Settings) -> None:
    stream = await sdk.chat.completions.create(
        model="default", messages=MESSAGES, stream=True, stream_options={"include_usage": True}
    )
    parts = [part async for part in stream]

    text = "".join(p.choices[0].delta.content or "" for p in parts if p.choices)
    assert text.strip()
    assert {p.model for p in parts} == {settings.primary_model} and len({p.id for p in parts}) == 1
    finishes = [
        p.choices[0].finish_reason for p in parts if p.choices and p.choices[0].finish_reason
    ]
    assert finishes == ["stop"]
    assert parts[-1].usage is not None and parts[-1].usage.completion_tokens > 0


async def test_sdk_non_stream_from_real_ollama(sdk: AsyncOpenAI, settings: Settings) -> None:
    completion = await sdk.chat.completions.create(model="default", messages=MESSAGES)

    assert (completion.choices[0].message.content or "").strip()
    assert completion.model == settings.primary_model
    assert completion.usage is not None and completion.usage.total_tokens > 0


async def test_hang_up_mid_stream_frees_ollama_for_the_next_request(sdk: AsyncOpenAI) -> None:
    stream = await sdk.chat.completions.create(model="default", messages=LONG, stream=True)
    async for part in stream:
        if part.choices and part.choices[0].delta.content:
            break  # first token received: hang up with ~500 words still to generate
    await stream.close()

    started = time.perf_counter()
    follow_up = await sdk.chat.completions.create(model="default", messages=MESSAGES, stream=True)
    async for part in follow_up:
        if part.choices and part.choices[0].delta.content:
            break
    await follow_up.close()

    assert time.perf_counter() - started < FREED_WITHIN_S
