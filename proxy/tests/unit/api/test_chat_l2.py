"""T5.5: L2 through the endpoint (docs/design.md steps 8 and 13).

After an L1 miss an eligible request is embedded once; a surviving L2 candidate is replayed
with `X-Cache: HIT-L2` and backfilled into L1; a miss is answered by the model and written
to L1 and L2 with the same vector. Any L2 trouble is a miss, never an error.
"""

import json
import uuid
from collections.abc import Iterator
from typing import Any

import fakeredis
import pytest
import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient
from qdrant_client import AsyncQdrantClient

from gateway.auth.keys import generate_key
from gateway.auth.tenant_state import TenantState
from gateway.cache.exact import ExactCache
from gateway.cache.keys import normalize_text
from gateway.cache.semantic import COLLECTION, SemanticCache
from gateway.config import Settings
from gateway.guardrails.runner import GuardRunner
from gateway.main import create_app
from gateway.pipeline.l2 import SemanticLookup
from gateway.providers.base import ChatResult, Usage
from gateway.providers.embeddings import EmbeddingUnavailableError
from tests.fakes.auth import (
    AUTH_HEADERS,
    DEFAULT_POLICY,
    TEST_ISSUED,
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
from tests.unit.pipeline.test_l2 import FakeEmbedder, FakeEntities

pytestmark = pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning")

OTHER_ISSUED = generate_key(TEST_PEPPER)
OTHER_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-0000000000cc")
OTHER_HEADERS = {"Authorization": f"Bearer {OTHER_ISSUED.plaintext}"}
QUESTION = "What is the refund window for order canary-4471?"
PARAPHRASE = "What's the refund window for order canary-4471?"
NEAR_MISS = "What is the refund window for order canary-9999?"
ANSWER = "Thirty days. answer-canary-3318"
VEC = (1.0, 0.0, 0.0, 0.0)
URL = "/v1/chat/completions"
STREAM_SCRIPT = [chunk("Thirty days. "), chunk("answer-canary-3318", finish="stop"), usage_chunk()]


def settings() -> Settings:
    return Settings(_env_file=None, primary_model="primary-x", fallback_model="fallback-y")  # type: ignore[call-arg]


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


@pytest.fixture
def embedder() -> FakeEmbedder:
    texts = (QUESTION, PARAPHRASE, NEAR_MISS)
    return FakeEmbedder({normalize_text(t): VEC for t in texts})


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider(
        script=list(STREAM_SCRIPT),
        result=ChatResult("chatcmpl-up", "up", ANSWER, "stop", Usage(9, 2)),
    )


@pytest.fixture
def qdrant() -> AsyncQdrantClient:
    return AsyncQdrantClient(location=":memory:")


def build(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
    *,
    ns: int = 1,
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
    semantic = SemanticLookup(
        SemanticCache(qdrant, dim=len(VEC)),
        embedder,
        FakeEntities(),
        None,
        timeout_s=0.25,
        embedding_model="embed-model",
    )
    return create_app(
        settings(),
        provider=provider,
        authenticator=make_authenticator(directory=keys, tenant_directory=tenants),
        rate_gate=make_rate_gate(RecordingLimiter()),
        guards=guards,
        exact_cache=ExactCache(redis),
        semantic=semantic,
    )


@pytest.fixture
def app(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
) -> FastAPI:
    return build(provider, server, guards, embedder, qdrant)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, headers=AUTH_HEADERS) as test_client:
        yield test_client


def exact_keys(server: fakeredis.FakeServer) -> list[str]:
    return sorted(fakeredis.FakeRedis(server=server, decode_responses=True).keys("exact:*"))


def l2_points(client: TestClient, qdrant: AsyncQdrantClient) -> int:
    portal = client.portal
    assert portal is not None
    return portal.call(qdrant.count, COLLECTION).count


def stream_text(raw: str) -> str:
    text = ""
    for line in raw.splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[len("data: ") :]).get("choices", []):
                text += choice["delta"].get("content") or ""
    return text


# --- hits ------------------------------------------------------------------------------------


def test_paraphrase_is_an_l2_hit_backfilled_into_l1(
    client: TestClient,
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    qdrant: AsyncQdrantClient,
) -> None:
    first = client.post(URL, json=body())
    assert first.headers["x-cache"] == "MISS"
    assert l2_points(client, qdrant) == 1

    second = client.post(URL, json=body(PARAPHRASE))

    assert second.status_code == 200
    assert second.headers["x-cache"] == "HIT-L2"
    assert second.json()["choices"][0]["message"]["content"] == ANSWER
    assert second.json()["usage"]["total_tokens"] == 11  # the stored usage
    assert len(provider.calls) == 1
    assert len(exact_keys(server)) == 2  # the paraphrase's own L1 entry (backfill)
    third = client.post(URL, json=body(PARAPHRASE))
    assert third.headers["x-cache"] == "HIT-L1"


def test_l2_hit_counts_the_hit(client: TestClient, qdrant: AsyncQdrantClient) -> None:
    client.post(URL, json=body())
    client.post(URL, json=body(PARAPHRASE))

    portal = client.portal
    assert portal is not None
    points, _ = portal.call(lambda: qdrant.scroll(COLLECTION, with_payload=True))
    assert [p.payload["hit_count"] for p in points if p.payload] == [1]


def test_stream_paraphrase_is_replayed_from_l2(client: TestClient, provider: FakeProvider) -> None:
    client.post(URL, json=body())

    response = client.post(URL, json=body(PARAPHRASE, stream=True))

    assert response.headers["x-cache"] == "HIT-L2"
    assert stream_text(response.text) == ANSWER
    assert len(provider.calls) == 1


def test_streamed_miss_is_written_to_l2(client: TestClient, qdrant: AsyncQdrantClient) -> None:
    client.post(URL, json=body(stream=True))

    assert l2_points(client, qdrant) == 1
    assert client.post(URL, json=body(PARAPHRASE)).headers["x-cache"] == "HIT-L2"


# --- misses ----------------------------------------------------------------------------------


def test_near_miss_goes_to_the_model(client: TestClient, provider: FakeProvider) -> None:
    client.post(URL, json=body())

    response = client.post(URL, json=body(NEAR_MISS))

    assert response.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 2


def test_other_tenant_never_gets_the_l2_answer(client: TestClient, provider: FakeProvider) -> None:
    client.post(URL, json=body())

    response = client.post(URL, json=body(PARAPHRASE), headers=OTHER_HEADERS)

    assert response.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 2


def test_one_embedding_per_miss_reused_for_the_write(
    client: TestClient, embedder: FakeEmbedder
) -> None:
    client.post(URL, json=body())

    assert embedder.calls == [normalize_text(QUESTION)]


def test_refresh_skips_the_l2_read_but_writes(
    client: TestClient, provider: FakeProvider, qdrant: AsyncQdrantClient
) -> None:
    client.post(URL, json=body())

    response = client.post(URL, json=body(PARAPHRASE, cache="refresh"))

    assert response.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 2
    assert l2_points(client, qdrant) == 2


@pytest.mark.parametrize(
    "extra", [{"cache": "bypass"}, {"temperature": None}, {"temperature": 0.9}]
)
def test_bypass_and_ineligible_requests_are_never_embedded(
    client: TestClient, embedder: FakeEmbedder, extra: dict[str, Any]
) -> None:
    request = {k: v for k, v in body(**extra).items() if v is not None}

    client.post(URL, json=request)

    assert embedder.calls == []


def test_semantic_disabled_tenant_skips_l2(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
) -> None:
    app = build(provider, server, guards, embedder, qdrant, semantic_enabled=False)
    with TestClient(app, headers=AUTH_HEADERS) as client:
        client.post(URL, json=body())
        response = client.post(URL, json=body(PARAPHRASE))

        assert response.headers["x-cache"] == "MISS"
        assert embedder.calls == []
        assert l2_points(client, qdrant) == 0


def test_embedding_failure_is_a_miss_and_skips_the_l2_write(
    client: TestClient,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
    server: fakeredis.FakeServer,
) -> None:
    embedder.error = EmbeddingUnavailableError("embedding failed")

    response = client.post(URL, json=body())

    assert response.status_code == 200
    assert response.headers["x-cache"] == "MISS"
    assert l2_points(client, qdrant) == 0
    assert len(exact_keys(server)) == 1  # L1 is still written


def test_logs_hold_no_prompt_or_answer(app: FastAPI) -> None:
    with TestClient(app, headers=AUTH_HEADERS) as client:
        with structlog.testing.capture_logs() as logs:
            client.post(URL, json=body())
            client.post(URL, json=body(PARAPHRASE))
            client.post(URL, json=body(NEAR_MISS))

    text = repr(logs)
    assert "canary" not in text
    assert "refund" not in text
    assert {"event": "l2_lookup", "outcome": "hit", "similarity": 1.0, "log_level": "info"} in [
        {k: v for k, v in entry.items() if k in ("event", "outcome", "similarity", "log_level")}
        for entry in logs
    ]


# --- PII never reaches L2 (PII audit, ADR-005, ADR-015) ---------------------------------------

EMAIL_PROMPT = "Which form do I file? Contact me at pii-canary@example.com"


def all_payloads(client: TestClient, qdrant: AsyncQdrantClient) -> list[dict[str, Any]]:
    portal = client.portal
    assert portal is not None
    if not portal.call(qdrant.collection_exists, COLLECTION):
        return []
    points, _ = portal.call(lambda: qdrant.scroll(COLLECTION, with_payload=True, limit=1000))
    return [p.payload or {} for p in points]


def test_pii_mode_off_never_uses_l2(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
) -> None:
    embedder.vectors[normalize_text(EMAIL_PROMPT)] = VEC
    app = build(provider, server, guards, embedder, qdrant, pii_mode="off")
    with TestClient(app, headers=AUTH_HEADERS) as client:
        client.post(URL, json=body(EMAIL_PROMPT))
        response = client.post(URL, json=body(EMAIL_PROMPT))

        assert response.headers["x-cache"] == "HIT-L1"  # L1 holds only a digest of the prompt
        assert embedder.calls == []
        assert all_payloads(client, qdrant) == []


@pytest.mark.parametrize("mode", ["flag", "redact"])
def test_pii_prompt_is_never_embedded_or_stored(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
    mode: str,
) -> None:
    app = build(provider, server, guards, embedder, qdrant, pii_mode=mode)
    with TestClient(app, headers=AUTH_HEADERS) as client:
        response = client.post(URL, json=body(EMAIL_PROMPT, stream=mode == "flag"))

        assert response.headers["x-cache"] == "INELIGIBLE"
        assert embedder.calls == []
        assert all_payloads(client, qdrant) == []


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("content", "finish"),
    [("Write to pii-canary@example.com for help.", "stop"), ("Thirty", "length"), ("", "stop")],
)
def test_unwritable_answer_never_reaches_l2(
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
    content: str,
    finish: str,
    stream: bool,
) -> None:
    provider = FakeProvider(
        script=[chunk(content or None, finish=finish), usage_chunk()],
        result=ChatResult("chatcmpl-up", "up", content, finish, Usage(9, 2)),
    )
    app = build(provider, server, guards, embedder, qdrant)
    with TestClient(app, headers=AUTH_HEADERS) as client:
        client.post(URL, json=body(stream=stream))

        assert all_payloads(client, qdrant) == []
        assert exact_keys(server) == []


# --- tenant isolation over the whole pipeline (AT-3 for L2) ------------------------------------


def test_at3_l2_other_tenant_never_hits_on_random_prompts(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    qdrant: AsyncQdrantClient,
) -> None:
    import random

    rng = random.Random(20261211)  # noqa: S311 - reproducible test data, not security
    words = ["capital", "river", "France", "Peru", "largest", "oldest", "city", "lake", "why"]
    prompts = sorted({" ".join(rng.choices(words, k=6)) + f" #{i}?" for i in range(100)})
    embedder = FakeEmbedder({normalize_text(p): VEC for p in prompts})
    app = build(provider, server, guards, embedder, qdrant)
    with TestClient(app, headers=AUTH_HEADERS) as client:
        for prompt in prompts:
            client.post(URL, json=body(prompt))
        calls = len(provider.calls)
        for prompt in prompts:
            spoofed = {**OTHER_HEADERS, "X-Tenant-Id": str(TEST_TENANT_ID)}
            response = client.post(URL, json=body(prompt), headers=spoofed)
            assert response.headers["x-cache"] == "MISS"

        assert len(provider.calls) == calls + len(prompts)
        tenants = {p["tenant_id"] for p in all_payloads(client, qdrant)}
        assert tenants == {str(TEST_TENANT_ID), str(OTHER_TENANT_ID)}
        assert sum(
            p["tenant_id"] == str(OTHER_TENANT_ID) for p in all_payloads(client, qdrant)
        ) == len(prompts)


def test_flushed_namespace_misses_l2(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
) -> None:
    with TestClient(
        build(provider, server, guards, embedder, qdrant, ns=1), headers=AUTH_HEADERS
    ) as client:
        client.post(URL, json=body())
    with TestClient(
        build(provider, server, guards, embedder, qdrant, ns=2), headers=AUTH_HEADERS
    ) as client:
        response = client.post(URL, json=body(PARAPHRASE))

    assert response.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 2


def test_qdrant_search_failure_is_a_normal_miss(
    client: TestClient, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway.cache.semantic import SemanticCacheUnavailableError

    async def broken(*args: object, **kwargs: object) -> None:
        raise SemanticCacheUnavailableError("search")

    monkeypatch.setattr(SemanticCache, "search", broken)

    response = client.post(URL, json=body())

    assert response.status_code == 200
    assert response.headers["x-cache"] == "MISS"
    assert len(provider.calls) == 1


def test_backfill_never_outlives_the_l2_entry(
    provider: FakeProvider,
    server: fakeredis.FakeServer,
    guards: GuardRunner,
    embedder: FakeEmbedder,
    qdrant: AsyncQdrantClient,
) -> None:
    app = build(
        provider,
        server,
        guards,
        embedder,
        qdrant,
        semantic_ttl_seconds=120,
        exact_ttl_seconds=86400,
    )
    with TestClient(app, headers=AUTH_HEADERS) as client:
        client.post(URL, json=body())
        assert client.post(URL, json=body(PARAPHRASE)).headers["x-cache"] == "HIT-L2"

    redis = fakeredis.FakeRedis(server=server, decode_responses=True)
    ttls = sorted(redis.ttl(key) for key in exact_keys(server))
    assert ttls[0] <= 120  # the backfill
    assert ttls[1] > 3600  # the original L1 write
