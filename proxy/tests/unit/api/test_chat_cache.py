"""L1 exact cache through the endpoint (T4.4, docs/design.md steps 6-7 and 12-13).

`X-Cache` reports HIT-L1 / MISS / BYPASS / INELIGIBLE. Only eligible, complete, checked
answers are written, keyed by the authenticated tenant and its cache namespace.
"""

import io
import json
import random
import uuid
from collections.abc import Iterator
from typing import Any

import fakeredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openai import OpenAI

from gateway.api.schemas import INVALID_TEXT
from gateway.auth.keys import generate_key
from gateway.auth.tenant_state import TenantState
from gateway.cache.exact import ExactCache
from gateway.config import Settings
from gateway.guardrails.runner import GuardRunner
from gateway.logs import configure_logging
from gateway.main import create_app
from gateway.providers.base import ChatResult, ProviderStreamError, Usage
from tests.fakes.auth import (
    AUTH_HEADERS,
    DEFAULT_POLICY,
    TEST_ISSUED,
    TEST_KEY,
    TEST_KEY_ID,
    TEST_PEPPER,
    TEST_TENANT_ID,
    InMemoryKeyDirectory,
    InMemoryTenantDirectory,
    make_authenticator,
)
from tests.fakes.guards import make_guards
from tests.fakes.ratelimit import RecordingLimiter, make_rate_gate
from tests.unit.api.fake_provider import FakeProvider, chunk, usage_chunk

OTHER_ISSUED = generate_key(TEST_PEPPER)
OTHER_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-0000000000cc")
OTHER_HEADERS = {"Authorization": f"Bearer {OTHER_ISSUED.plaintext}"}
QUESTION = "What is the capital of France?"
ANSWER = "The capital of France is Paris."
STREAM_SCRIPT = [chunk("The capital of France "), chunk("is Paris.", finish="stop"), usage_chunk()]
URL = "/v1/chat/completions"


def settings() -> Settings:
    return Settings(_env_file=None, primary_model="primary-x", fallback_model="fallback-y")  # type: ignore[call-arg]


def result(
    content: str = ANSWER, finish: str | None = "stop", usage: Usage | None = None
) -> ChatResult:
    return ChatResult("chatcmpl-up", "up", content, finish, usage or Usage(9, 2))


def body(content: str = QUESTION, **extra: Any) -> dict[str, Any]:
    return {
        "model": "default",
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
        **extra,
    }


@pytest.fixture(scope="module")
def guards() -> GuardRunner:
    return make_guards()


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


def build(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    *,
    ns: int = 1,
    limiter: RecordingLimiter | None = None,
    cache: bool = True,
    **policy: Any,
) -> FastAPI:
    keys = InMemoryKeyDirectory()
    keys.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    keys.add(OTHER_ISSUED, OTHER_TENANT_ID, uuid.uuid4())
    state = TenantState(
        status="active", cache_ns=ns, policy=DEFAULT_POLICY.model_copy(update=policy)
    )
    tenants = InMemoryTenantDirectory()
    tenants.add(TEST_TENANT_ID, state)
    tenants.add(OTHER_TENANT_ID, state)
    redis = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    return create_app(
        settings(),
        provider=provider,
        authenticator=make_authenticator(directory=keys, tenant_directory=tenants),
        rate_gate=make_rate_gate(limiter or RecordingLimiter()),
        guards=guards,
        exact_cache=ExactCache(redis) if cache else None,
    )


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider(script=list(STREAM_SCRIPT), result=result())


@pytest.fixture
def client(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> Iterator[TestClient]:
    with TestClient(build(provider, server, guards), headers=AUTH_HEADERS) as test_client:
        yield test_client


def exact_keys(server: fakeredis.FakeServer) -> list[str]:
    return sorted(fakeredis.FakeRedis(server=server, decode_responses=True).keys("exact:*"))


def stream_text(raw: str) -> str:
    text = ""
    for line in raw.splitlines():
        if line.startswith("data: {"):
            payload = json.loads(line[len("data: ") :])
            for choice in payload.get("choices", []):
                text += choice["delta"].get("content") or ""
    return text


# --- hits and misses -----------------------------------------------------------------------


def test_second_identical_request_is_an_l1_hit_without_calling_the_model(
    client: TestClient, provider: FakeProvider
) -> None:
    first = client.post(URL, json=body())
    second = client.post(URL, json=body())

    assert first.headers["x-cache"] == "MISS"
    assert second.headers["x-cache"] == "HIT-L1"
    assert second.json()["choices"][0]["message"]["content"] == ANSWER
    assert second.json()["usage"]["total_tokens"] == 11
    assert len(provider.calls) == 1


def test_a_hit_is_charged_its_stored_usage(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    limiter = RecordingLimiter()
    with TestClient(build(provider, server, guards, limiter=limiter), headers=AUTH_HEADERS) as c:
        c.post(URL, json=body())
        c.post(URL, json=body())

    assert limiter.settled[-1][1] == 11


def test_a_streamed_miss_is_written_and_replayed_as_a_stream(
    client: TestClient, provider: FakeProvider
) -> None:
    first = client.post(URL, json=body(stream=True))
    second = client.post(URL, json=body(stream=True))

    assert first.headers["x-cache"] == "MISS"
    assert second.headers["x-cache"] == "HIT-L1"
    assert second.headers["content-type"].startswith("text/event-stream")
    assert second.headers["cache-control"] == "no-cache"
    assert stream_text(second.text) == ANSWER
    assert second.text.endswith("data: [DONE]\n\n")
    assert len(provider.calls) == 1


def test_one_entry_serves_both_stream_and_json(client: TestClient, provider: FakeProvider) -> None:
    client.post(URL, json=body(stream=True))

    hit = client.post(URL, json=body())

    assert hit.headers["x-cache"] == "HIT-L1"
    assert hit.json()["choices"][0]["message"]["content"] == ANSWER


def test_the_openai_sdk_parses_replayed_hits(client: TestClient) -> None:
    sdk = OpenAI(base_url="http://testserver/v1", api_key=TEST_KEY, http_client=client)
    kwargs: dict[str, Any] = {
        "model": "default",
        "messages": [{"role": "user", "content": QUESTION}],
        "temperature": 0,
    }
    sdk.chat.completions.create(**kwargs)  # miss: written

    whole = sdk.chat.completions.create(**kwargs)
    pieces = sdk.chat.completions.create(
        **kwargs, stream=True, stream_options={"include_usage": True}
    )
    chunks = list(pieces)

    assert whole.choices[0].message.content == ANSWER
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices) == ANSWER
    assert chunks[-1].usage is not None and chunks[-1].usage.total_tokens == 11


def test_whitespace_variants_share_an_entry(client: TestClient, provider: FakeProvider) -> None:
    client.post(URL, json=body())

    hit = client.post(URL, json=body("  What is   the capital\nof France?  "))

    assert hit.headers["x-cache"] == "HIT-L1"
    assert len(provider.calls) == 1


SYSTEM_AND_USER = [
    {"role": "system", "content": "Be terse."},
    {"role": "user", "content": QUESTION},
]


@pytest.mark.parametrize(
    "variant",
    [
        body(max_tokens=50),
        body(temperature=0.2),
        {**body(), "messages": SYSTEM_AND_USER},
        body(QUESTION.upper()),
    ],
    ids=["max_tokens", "temperature", "system-prompt", "case"],
)
def test_a_change_that_can_change_the_answer_misses(
    client: TestClient, provider: FakeProvider, variant: dict[str, Any]
) -> None:
    client.post(URL, json=body())

    response = client.post(URL, json=variant)

    assert response.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 2


# --- modes ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "headers"),
    [
        ({"cache": "bypass"}, {}),
        ({}, {"X-Cache-Control": "bypass"}),
        ({}, {"X-Cache-Control": " BYPASS "}),
    ],
    ids=["body", "header", "header-case"],
)
def test_bypass_neither_reads_nor_writes(
    client: TestClient,
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    extra: dict[str, Any],
    headers: dict[str, str],
) -> None:
    client.post(URL, json=body())  # an entry exists

    response = client.post(URL, json=body(**extra), headers=headers)

    assert response.headers["x-cache"] == "BYPASS"
    assert len(provider.calls) == 2
    assert len(exact_keys(server)) == 1


def test_bypass_writes_nothing_on_its_own(client: TestClient, server: fakeredis.FakeServer) -> None:
    client.post(URL, json=body(cache="bypass"))

    assert exact_keys(server) == []


def test_an_unknown_cache_control_header_changes_nothing(client: TestClient) -> None:
    client.post(URL, json=body())

    assert (
        client.post(URL, json=body(), headers={"X-Cache-Control": "no-store"}).headers["x-cache"]
        == "HIT-L1"
    )


def test_refresh_skips_the_read_and_replaces_the_entry(
    client: TestClient, provider: FakeProvider
) -> None:
    client.post(URL, json=body())
    provider.result = result("Paris, on the Seine.")

    refreshed = client.post(URL, json=body(cache="refresh"))
    hit = client.post(URL, json=body())

    assert refreshed.headers["x-cache"] == "MISS"
    assert refreshed.json()["choices"][0]["message"]["content"] == "Paris, on the Seine."
    assert hit.json()["choices"][0]["message"]["content"] == "Paris, on the Seine."
    assert len(provider.calls) == 2


# --- never cached --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "request_body",
    [
        {k: v for k, v in body().items() if k != "temperature"},
        body(temperature=0.9),
        {
            **body(),
            "messages": [
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello"},
                {"role": "user", "content": QUESTION},
            ],
        },
        body(frequency_penalty=0.5),
    ],
    ids=["no-temperature", "hot", "multi-turn", "unsupported-param"],
)
def test_ineligible_requests_are_neither_read_nor_written(
    client: TestClient, server: fakeredis.FakeServer, request_body: dict[str, Any]
) -> None:
    response = client.post(URL, json=request_body)

    assert response.status_code == 200
    assert response.headers["x-cache"] == "INELIGIBLE"
    assert exact_keys(server) == []


def test_pii_in_flag_mode_is_ineligible(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    app = build(provider, server, guards, pii_mode="flag")
    with TestClient(app, headers=AUTH_HEADERS) as c:
        response = c.post(URL, json=body("Email jane.doe@example.com the summary"))

    assert response.headers["x-cache"] == "INELIGIBLE"
    assert response.headers["x-guardrail"] == "pii-flagged"
    assert exact_keys(server) == []


def test_a_tenant_with_the_cache_disabled_is_ineligible(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    app = build(provider, server, guards, cache_enabled=False)
    with TestClient(app, headers=AUTH_HEADERS) as c:
        response = c.post(URL, json=body())

    assert response.headers["x-cache"] == "INELIGIBLE"
    assert exact_keys(server) == []


def test_a_pii_request_is_redacted_ineligible_and_leaves_no_entry(
    client: TestClient, provider: FakeProvider, server: fakeredis.FakeServer
) -> None:
    response = client.post(URL, json=body("Email jane.doe@example.com the summary"))

    assert response.headers["x-cache"] == "INELIGIBLE"
    assert response.headers["x-guardrail"] == "pii-redacted"
    assert "jane.doe" not in provider.requests[0].messages[0].content
    assert exact_keys(server) == []


@pytest.mark.parametrize(
    "answer",
    [
        result(finish="length"),
        result(content="   "),
        result(content="I'm sorry, but I can't help with that."),
        result(content="Write to jane.doe@example.com for details."),
    ],
    ids=["cut-by-length", "blank", "refusal", "output-pii"],
)
def test_answers_that_must_not_be_cached_are_not_written(
    client: TestClient, provider: FakeProvider, server: fakeredis.FakeServer, answer: ChatResult
) -> None:
    provider.result = answer

    response = client.post(URL, json=body())

    assert response.status_code == 200
    assert response.headers["x-cache"] == "MISS"
    assert exact_keys(server) == []


@pytest.mark.parametrize(
    "script",
    [
        [chunk("The capital "), ProviderStreamError("boom")],
        [chunk("The capital of France is Paris.", finish="stop")],  # no usage reported
        [chunk("The capital of France is Paris.", finish="length"), usage_chunk()],
        [chunk("Mail jane.doe@example.com", finish="stop"), usage_chunk()],
    ],
    ids=["error-mid-stream", "no-usage", "cut-by-length", "output-pii"],
)
def test_streams_that_must_not_be_cached_are_not_written(
    client: TestClient, provider: FakeProvider, server: fakeredis.FakeServer, script: list[Any]
) -> None:
    provider.script = script

    client.post(URL, json=body(stream=True))

    assert exact_keys(server) == []


# --- isolation -----------------------------------------------------------------------------


def test_another_tenant_never_gets_the_entry(client: TestClient, provider: FakeProvider) -> None:
    client.post(URL, json=body())

    other = client.post(URL, json=body(), headers=OTHER_HEADERS)

    assert other.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 2


def test_tenant_hints_in_headers_or_body_change_nothing(
    client: TestClient, provider: FakeProvider, server: fakeredis.FakeServer
) -> None:
    client.post(URL, json=body())  # written for TEST_TENANT_ID

    spoofed_header = client.post(
        URL, json=body(), headers={**OTHER_HEADERS, "X-Tenant-Id": str(TEST_TENANT_ID)}
    )
    spoofed_body = client.post(
        URL, json=body(tenant_id=str(TEST_TENANT_ID), cache_ns=1), headers=OTHER_HEADERS
    )

    assert spoofed_header.headers["x-cache"] == "MISS"
    assert spoofed_body.headers["x-cache"] == "INELIGIBLE"  # unknown fields: never cached
    assert len(provider.calls) == 3
    keys = exact_keys(server)
    assert len(keys) == 2  # one per tenant: the spoofed request wrote under its own tenant
    assert sum(k.startswith(f"exact:{TEST_TENANT_ID}:1:") for k in keys) == 1
    assert sum(k.startswith(f"exact:{OTHER_TENANT_ID}:1:") for k in keys) == 1


def test_no_tenant_reads_another_tenants_entries_over_100_random_prompts(
    client: TestClient, provider: FakeProvider, server: fakeredis.FakeServer
) -> None:
    rng = random.Random(20261210)  # noqa: S311 - reproducible test data, not security
    words = ["capital", "river", "France", "Peru", "largest", "oldest", "city", "lake", "why"]
    prompts = {" ".join(rng.choices(words, k=6)) + f" #{i}?" for i in range(100)}
    for prompt in prompts:
        client.post(URL, json=body(prompt))

    statuses = {
        client.post(URL, json=body(prompt), headers=OTHER_HEADERS).headers["x-cache"]
        for prompt in prompts
    }

    assert statuses == {"MISS"}
    keys = exact_keys(server)
    assert sum(k.startswith(f"exact:{TEST_TENANT_ID}:") for k in keys) == len(prompts)
    assert sum(k.startswith(f"exact:{OTHER_TENANT_ID}:") for k in keys) == len(prompts)


def test_a_new_cache_namespace_misses_old_entries(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    with TestClient(build(provider, server, guards, ns=1), headers=AUTH_HEADERS) as c:
        c.post(URL, json=body())
    with TestClient(build(provider, server, guards, ns=2), headers=AUTH_HEADERS) as c:
        after_flush = c.post(URL, json=body())

    assert after_flush.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 2


# --- outages and logs ----------------------------------------------------------------------


def test_redis_down_is_a_miss_not_an_error(
    client: TestClient, provider: FakeProvider, server: fakeredis.FakeServer
) -> None:
    server.connected = False

    first = client.post(URL, json=body())
    second = client.post(URL, json=body(stream=True))

    assert first.status_code == 200 and first.headers["x-cache"] == "MISS"
    assert second.status_code == 200 and stream_text(second.text) == ANSWER
    assert len(provider.calls) == 2


def test_without_an_l1_store_requests_are_misses(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    with TestClient(build(provider, server, guards, cache=False), headers=AUTH_HEADERS) as c:
        c.post(URL, json=body())
        second = c.post(URL, json=body())

    assert second.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 2


def test_logs_carry_the_cache_status_but_never_the_digest_or_answer(
    client: TestClient, server: fakeredis.FakeServer
) -> None:
    logs = io.StringIO()
    configure_logging(settings(), stream=logs)

    client.post(URL, json=body())
    client.post(URL, json=body())
    server.connected = False
    client.post(URL, json=body())

    lines = [json.loads(line) for line in logs.getvalue().splitlines()]
    statuses = [line.get("cache_status") for line in lines if line["event"] == "request_completed"]
    assert statuses == ["miss", "hit_l1", "miss"]
    assert any(line["event"] == "cache_unavailable" for line in lines)
    server.connected = True
    digest = exact_keys(server)[0].rsplit(":", 1)[1]
    assert digest not in logs.getvalue()
    assert ANSWER not in logs.getvalue()
    assert QUESTION not in logs.getvalue()


class BrokenStore(ExactCache):
    """A bug (not a Redis error) in the L1 read."""

    async def get(self, tenant_id: uuid.UUID, ns: int, digest: str) -> None:  # type: ignore[override]
        raise RuntimeError("bug")


def test_an_unexpected_error_before_the_model_refunds_the_reservation(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    limiter = RecordingLimiter()
    app = build(provider, server, guards, limiter=limiter)
    app.state.exact_cache = BrokenStore(fakeredis.FakeAsyncRedis(server=server))
    with TestClient(app, headers=AUTH_HEADERS, raise_server_exceptions=False) as c:
        response = c.post(URL, json=body())

    assert response.status_code == 500
    assert [actual for _, actual in limiter.settled] == [0]
    assert provider.calls == []


def test_l1_is_skipped_while_the_limiter_is_degraded(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    # FM-2: once the rate gate has found Redis down, L1 is not tried at all (each read could
    # cost the 0.5 s Redis timeout); it comes back when the gate's probe finds Redis again.
    limiter = RecordingLimiter()
    app = build(provider, server, guards, limiter=limiter)
    with TestClient(app, headers=AUTH_HEADERS) as c:
        c.post(URL, json=body())
        cached = c.post(URL, json=body())
        limiter.down = True
        degraded = c.post(URL, json=body())

    assert cached.headers["x-cache"] == "HIT-L1"
    assert degraded.status_code == 200 and degraded.headers["x-cache"] == "MISS"
    assert app.state.rate_gate.degraded
    assert len(provider.calls) == 2


@pytest.mark.parametrize(
    "extra",
    [
        {"messages": [{"role": "user", "content": "odd a\ud800b question"}]},
        {"stop": ["\udfff"]},
        {"response_format": {"type": "json_object", "x\ud800": 1}},
    ],
)
def test_a_lone_surrogate_anywhere_is_a_400_without_calling_the_model(
    client: TestClient, provider: FakeProvider, extra: dict[str, Any]
) -> None:
    # "\ud800" is valid JSON but not Unicode text: no guard, cache or model can handle it,
    # so it is rejected at the boundary (not a 503 that invites a retry).
    raw = json.dumps({**body(), **extra}, ensure_ascii=True)

    response = client.post(URL, content=raw, headers={"content-type": "application/json"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert response.json()["error"]["message"] == INVALID_TEXT
    assert "ud800" not in response.text and "udfff" not in response.text
    assert provider.calls == []
