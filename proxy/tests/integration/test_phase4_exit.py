"""T4.6, Phase 4 exit (docs/implementation-plan.md, docs/testing.md section 2) over real
sockets: the gateway runs with uvicorn on a loopback port with its real lifespan (Postgres 16 +
Redis 7 containers, real spaCy guardrails, real Ollama client) in front of the scriptable mock
Ollama. The T4.4 unit suite covers the same rules through ASGITransport and fakeredis; this
file proves them on the real stack and measures HIT-L1 latency.

Latency is measured against the gateway in its own uvicorn process (as deployed: the
Dockerfile's command). With the timing client and the server on one event loop, every round
trip costs ~45 ms more, for any app (a bare Starlette `/healthz`: 48 ms in one loop, 2.5 ms
across processes; T4.6 progress log), so in-process numbers would measure the harness.
The gateway reaches Redis directly on the container's bridge address, as a service on a
Compose network does (owner's choice for the exit, T4.6). Through Docker's published port
each of a hit's ~5 Redis round trips costs ~0.8 ms more and p95 is ~22 ms: see the Phase 10
note in docs/deployment.md.

The 15 ms target is judged on the median p95 over several runs, recorded in progress.md (owner's
choice: on the dev laptop one run's p95 ranges 11-21 ms around a ~14 ms median, so a hard
assertion would flake). The test asserts only a regression ceiling, which catches a blocked
event loop or a harness artifact (the same-loop setup measured ~65 ms), and prints the numbers.

Exit: second identical request is HIT-L1 with p95 < 15 ms; whitespace variants match while a
different `max_tokens` or system prompt does not; an interrupted mock stream is never cached;
the OpenAI SDK parses the replay.
"""

import asyncio
import os
import socket
import statistics
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import AsyncOpenAI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.config import Settings
from gateway.main import create_app
from tests.fakes.auth import TEST_ADMIN_TOKEN, TEST_PEPPER
from tests.fakes.mock_ollama import MockOllama, Script, serve_app

pytestmark = pytest.mark.integration

ADMIN = {"Authorization": f"Bearer {TEST_ADMIN_TOKEN}"}
HIT_P95_TARGET_MS = 15.0  # judged on recorded runs, not asserted (see module docstring)
HIT_P95_CEILING_MS = 50.0  # asserted: a regression, not noise
TIMED_REQUESTS = 200
WARMUP_REQUESTS = 20
MISS_REQUESTS = 50
STARTUP_TIMEOUT_S = 60.0  # the lifespan loads spaCy (~6 s on the dev laptop)
WRITE_WAIT_S = 3.0  # the L1 write runs after the response (background task / finish hook)
SETTLE_S = 0.5  # long enough for a write that should not happen to have happened
ANSWER_CHUNKS = ("Paris is ", "the capital ", "of France.")
ANSWER = "".join(ANSWER_CHUNKS)
QUESTION = "What is the capital of France?"
POLICY: dict[str, Any] = {  # defaults, except limits high enough for the timed loops
    "rpm": 100000,
    "burst": 10000,
    "daily_token_budget": 10**9,
    "max_prompt_tokens": 2000,
    "pii_mode": "redact",
    "injection_mode": "flag",
    "banned_patterns": [],
    "cache_enabled": True,
    "semantic_enabled": True,
    "similarity_threshold": 0.9,
    "verify_band": 0.0,
    "max_cache_temperature": 0.3,
    "exact_ttl_seconds": 3600,
    "semantic_ttl_seconds": 86400,
    "output_mode": "streaming",
}


def chat(content: str = QUESTION, **extra: Any) -> dict[str, Any]:
    return {
        "model": "default",
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
        **extra,
    }


@dataclass
class Gateway:
    url: str
    http: httpx.AsyncClient
    redis: Redis
    mock: MockOllama
    tenant_id: str
    key: str

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"}

    async def post(self, body: dict[str, Any]) -> httpx.Response:
        response = await self.http.post("/v1/chat/completions", json=body, headers=self.auth)
        assert response.status_code == 200, response.text
        return response

    async def exact_keys(self) -> list[str]:
        return [k async for k in self.redis.scan_iter(match=f"exact:{self.tenant_id}:*")]

    async def wait_for_entries(self, count: int) -> None:
        deadline = time.monotonic() + WRITE_WAIT_S
        while len(await self.exact_keys()) < count:
            assert time.monotonic() < deadline, f"expected {count} cache entries"
            await asyncio.sleep(0.02)


async def provision(http: httpx.AsyncClient) -> tuple[str, str]:
    """A tenant with POLICY and one key: (tenant id, plaintext key)."""
    tenant = (await http.post("/admin/tenants", json={"name": "t"}, headers=ADMIN)).json()
    put = await http.put(f"/admin/tenants/{tenant['id']}/policy", json=POLICY, headers=ADMIN)
    assert put.status_code == 200, put.text
    key = await http.post(f"/admin/tenants/{tenant['id']}/keys", json={"name": "ci"}, headers=ADMIN)
    return tenant["id"], key.json()["key"]


@pytest.fixture
async def gateway(engine: AsyncEngine, database_url: str, redis_url: str) -> AsyncIterator[Gateway]:
    """The app in this test's event loop: fine for behavior, not for timing."""
    mock = MockOllama(script=Script(chunks=ANSWER_CHUNKS))
    async with mock.serve() as mock_url:
        settings = Settings(  # type: ignore[call-arg]
            _env_file=None,
            database_url=database_url,
            redis_url=redis_url,
            api_key_pepper=TEST_PEPPER,
            admin_token=TEST_ADMIN_TOKEN,
            ollama_base_url=mock_url,
        )
        app = create_app(settings)
        async with serve_app(app, lifespan="on") as url, httpx.AsyncClient(base_url=url) as http:
            await app.state.redis.flushdb()
            tenant_id, key = await provision(http)
            yield Gateway(url, http, app.state.redis, mock, tenant_id, key)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


@pytest.fixture
async def gateway_process(
    engine: AsyncEngine, database_url: str, redis_direct_url: str | None, tmp_path: Path
) -> AsyncIterator[Gateway]:
    """The gateway as its own uvicorn process (the Dockerfile's command), for timing. Runs in
    an empty directory, so the repo's `.env` is never read; all settings come from the env."""
    if redis_direct_url is None:
        pytest.skip("Redis bridge address not routable here: would time Docker's port proxy")
    redis_url = redis_direct_url
    mock = MockOllama(script=Script(chunks=ANSWER_CHUNKS))
    port = free_port()
    async with mock.serve() as mock_url:
        env = {
            **os.environ,
            "DATABASE_URL": database_url,
            "REDIS_URL": redis_url,
            "API_KEY_PEPPER": TEST_PEPPER,
            "ADMIN_TOKEN": TEST_ADMIN_TOKEN,
            "OLLAMA_BASE_URL": mock_url,
        }
        command = [sys.executable, "-m", "uvicorn", "gateway.main:app", "--port", str(port)]
        command += ["--no-access-log", "--ws", "none", "--log-level", "warning"]
        log = (tmp_path / "gateway.log").open("wb")
        process = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=log, stderr=log)  # noqa: ASYNC220, S603 - fixed argv, started once
        url = f"http://127.0.0.1:{port}"
        redis = Redis.from_url(redis_url)
        try:
            async with httpx.AsyncClient(base_url=url) as http:
                await wait_until_up(http, process, tmp_path / "gateway.log")
                await redis.flushdb()
                tenant_id, key = await provision(http)
                yield Gateway(url, http, redis, mock, tenant_id, key)
        finally:
            process.terminate()
            await asyncio.to_thread(process.wait, 10)
            log.close()
            await redis.aclose()


async def wait_until_up(
    http: httpx.AsyncClient, process: subprocess.Popen[bytes], log: Path
) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while True:
        assert process.poll() is None, "gateway exited during startup: see gateway.log"
        assert time.monotonic() < deadline, "gateway did not start"
        try:
            if (await http.get("/healthz")).status_code == 200:
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.2)


def p95(samples_ms: list[float]) -> float:
    ordered = sorted(samples_ms)
    return ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]


def summary(name: str, samples_ms: list[float]) -> str:
    return (
        f"{name}: n={len(samples_ms)} p50={statistics.median(samples_ms):.2f} ms "
        f"p95={p95(samples_ms):.2f} ms max={max(samples_ms):.2f} ms"
    )


async def timed_hits(gw: Gateway, body: dict[str, Any], *, stream: bool) -> list[float]:
    """Client-side wall time per request, the whole body read (all SSE events for a stream)."""
    samples: list[float] = []
    for i in range(WARMUP_REQUESTS + TIMED_REQUESTS):
        started = time.perf_counter()
        response = await gw.http.post("/v1/chat/completions", json=body, headers=gw.auth)
        _ = response.content  # httpx has read the whole body already; keep it explicit
        elapsed_ms = (time.perf_counter() - started) * 1000
        assert response.headers["x-cache"] == "HIT-L1", response.headers["x-cache"]
        if stream:
            assert response.text.rstrip().endswith("data: [DONE]")
        if i >= WARMUP_REQUESTS:
            samples.append(elapsed_ms)
    return samples


async def timed(call: Any, count: int) -> list[float]:
    samples: list[float] = []
    for _ in range(count):
        started = time.perf_counter()
        await call()
        samples.append((time.perf_counter() - started) * 1000)
    return samples


async def test_second_identical_request_is_hit_l1_and_its_latency_is_recorded(
    gateway_process: Gateway, capsys: pytest.CaptureFixture[str]
) -> None:
    gw = gateway_process
    first = await gw.post(chat())
    assert first.headers["x-cache"] == "MISS"
    await gw.wait_for_entries(1)

    floor = await timed(lambda: gw.http.get("/healthz"), TIMED_REQUESTS)
    json_hits = await timed_hits(gw, chat(), stream=False)
    sse_hits = await timed_hits(gw, chat(stream=True), stream=True)
    statuses: list[str] = []

    async def miss(i: int) -> None:  # distinct prompts: each one reaches the (instant) mock
        statuses.append((await gw.post(chat(f"{QUESTION} ({i})"))).headers["x-cache"])

    counter = iter(range(MISS_REQUESTS))
    misses = await timed(lambda: miss(next(counter)), MISS_REQUESTS)

    with capsys.disabled():
        for line in (
            summary("GET /healthz (HTTP floor)", floor),
            summary("HIT-L1 JSON", json_hits),
            summary("HIT-L1 SSE", sse_hits),
            summary("MISS vs instant mock", misses),
            f"target (median of runs): HIT-L1 p95 < {HIT_P95_TARGET_MS:.0f} ms",
        ):
            print(f"\n[T4.6] {line}")  # noqa: T201 - the exit number, recorded in progress.md
    assert statuses == ["MISS"] * MISS_REQUESTS
    assert len(gw.mock.chat_requests) == 1 + MISS_REQUESTS  # no hit reached the model
    assert p95(json_hits) < HIT_P95_CEILING_MS
    assert p95(sse_hits) < HIT_P95_CEILING_MS


async def test_whitespace_variants_hit_and_max_tokens_or_system_changes_miss(
    gateway: Gateway,
) -> None:
    await gateway.post(chat())
    await gateway.wait_for_entries(1)

    variants = {
        "spaces and newline": chat("  What is   the capital\nof France?  "),
        "tab": chat("What\tis the capital of France?"),
    }
    misses = {
        "max_tokens": chat(max_tokens=50),
        "other max_tokens": chat(max_tokens=51),
        "system prompt": {
            **chat(),
            "messages": [
                {"role": "system", "content": "Be terse."},
                {"role": "user", "content": QUESTION},
            ],
        },
        "other system prompt": {
            **chat(),
            "messages": [
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": QUESTION},
            ],
        },
    }

    hit_status = {name: (await gateway.post(b)).headers["x-cache"] for name, b in variants.items()}
    miss_status = {name: (await gateway.post(b)).headers["x-cache"] for name, b in misses.items()}

    assert hit_status == dict.fromkeys(variants, "HIT-L1")
    assert miss_status == dict.fromkeys(misses, "MISS")
    await gateway.wait_for_entries(1 + len(misses))  # each miss is its own entry
    again = {name: (await gateway.post(b)).headers["x-cache"] for name, b in misses.items()}
    assert again == dict.fromkeys(misses, "HIT-L1")


@pytest.mark.parametrize(
    "script",
    [
        Script(chunks=ANSWER_CHUNKS, failure="truncate"),  # ends without [DONE]
        Script(chunks=ANSWER_CHUNKS, failure="drop"),  # connection aborted mid-body
        Script(chunks=ANSWER_CHUNKS, failure="malformed_json"),
        Script(chunks=ANSWER_CHUNKS, finish_reason="length"),  # complete, but cut by the model
    ],
    ids=["truncate", "drop", "malformed_json", "finish_length"],
)
@pytest.mark.parametrize("stream", [True, False], ids=["sse", "json"])
async def test_an_interrupted_or_incomplete_upstream_stream_is_never_cached(
    gateway: Gateway, script: Script, stream: bool
) -> None:
    gateway.mock.script = script
    await gateway.http.post("/v1/chat/completions", json=chat(stream=stream), headers=gateway.auth)
    await asyncio.sleep(SETTLE_S)
    assert await gateway.exact_keys() == []

    gateway.mock.script = Script(chunks=ANSWER_CHUNKS)  # control: the same request now caches
    assert (await gateway.post(chat(stream=stream))).headers["x-cache"] == "MISS"
    await gateway.wait_for_entries(1)


async def test_a_client_hang_up_mid_stream_is_never_cached(gateway: Gateway) -> None:
    gateway.mock.script = Script(chunks=tuple(f"w{i} " for i in range(40)), chunk_delay_s=0.05)
    async with gateway.http.stream(
        "POST", "/v1/chat/completions", json=chat(stream=True), headers=gateway.auth
    ) as response:
        async for line in response.aiter_lines():
            if line.startswith("data: ") and "w0" in line:
                break  # leaving the block closes the connection mid-answer

    assert await gateway.mock.wait_until_no_open_streams(timeout_s=1.0)  # upstream freed
    await asyncio.sleep(SETTLE_S)
    assert await gateway.exact_keys() == []
    gateway.mock.script = Script(chunks=ANSWER_CHUNKS)
    assert (await gateway.post(chat(stream=True))).headers["x-cache"] == "MISS"


async def test_the_openai_sdk_parses_replayed_hits(gateway: Gateway) -> None:
    sdk = AsyncOpenAI(base_url=f"{gateway.url}/v1", api_key=gateway.key, max_retries=0)
    kwargs: dict[str, Any] = {
        "model": "default",
        "messages": [{"role": "user", "content": QUESTION}],
        "temperature": 0,
    }
    original = await sdk.chat.completions.create(**kwargs)
    await gateway.wait_for_entries(1)

    whole_raw = await sdk.chat.completions.with_raw_response.create(**kwargs)
    whole = whole_raw.parse()
    pieces_raw = await sdk.chat.completions.with_raw_response.create(
        **kwargs, stream=True, stream_options={"include_usage": True}
    )
    chunks = [chunk async for chunk in pieces_raw.parse()]
    await sdk.close()

    assert whole_raw.headers["x-cache"] == pieces_raw.headers["x-cache"] == "HIT-L1"
    assert original.choices[0].message.content == ANSWER
    assert whole.choices[0].message.content == ANSWER
    assert whole.choices[0].finish_reason == "stop"
    assert whole.usage is not None and whole.usage == original.usage
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices) == ANSWER
    assert chunks[-1].usage is not None and chunks[-1].usage == original.usage
    assert len(gateway.mock.chat_requests) == 1
