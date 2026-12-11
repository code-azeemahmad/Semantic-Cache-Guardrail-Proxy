"""T5.5: the L2 step (`pipeline/l2.py`, docs/design.md section 5) over Qdrant local mode.

Embed + search + mismatch guard share one deadline; the optional verifier runs after it
with its own deadline, at most once per request and never two at a time. Every failure is
a miss with a fixed outcome label; only cancellation propagates.
"""

import asyncio
import math
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
import structlog
from prometheus_client import REGISTRY
from qdrant_client import AsyncQdrantClient

from gateway.cache.exact import CachedUsage
from gateway.cache.keys import CacheKey
from gateway.cache.mismatch import Entity
from gateway.cache.semantic import COLLECTION, SemanticCache, SemanticCacheUnavailableError
from gateway.cache.verifier import Verifier
from gateway.pipeline.l2 import L2_RETRY_S, L2Scope, SemanticLookup
from gateway.providers.base import ChatResult
from gateway.providers.embeddings import EmbeddingUnavailableError
from tests.unit.api.fake_provider import FakeProvider

pytestmark = pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning")

DIM = 4
TENANT_A = uuid.UUID("00000000-0000-4000-8000-00000000000a")
TENANT_B = uuid.UUID("00000000-0000-4000-8000-00000000000b")
NOW = 1_800_000_000
STORED = "is the refund window 30 days for case-canary-5521"
PARAPHRASE = "is the refund period 30 days for case-canary-5521"
NEAR_MISS = "is the refund window 60 days for case-canary-5521"
ANSWER = "Yes, thirty days. answer-canary-7730"
SAME = (1.0, 0.0, 0.0, 0.0)
BORDERLINE = (0.92, math.sqrt(1 - 0.92**2), 0.0, 0.0)  # cosine 0.92 with SAME
FAR = (0.0, 1.0, 0.0, 0.0)


def key(n: int) -> CacheKey:
    return CacheKey(digest=f"{n:064x}", system_hash="", params_hash="b" * 64)


def scope(
    prompt: str = STORED,
    *,
    tenant: uuid.UUID = TENANT_A,
    n: int = 1,
    band: float = 0.0,
    ns: int = 1,
) -> L2Scope:
    return L2Scope(
        tenant_id=tenant,
        ns=ns,
        model="chat-model",
        key=key(n),
        prompt_norm=prompt,
        threshold=0.9,
        verify_band=band,
        ttl_s=3600,
    )


@dataclass
class FakeEmbedder:
    vectors: dict[str, tuple[float, ...]]
    delay_s: float = 0.0
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    async def embed(self, text: str) -> tuple[float, ...]:
        self.calls.append(text)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return self.vectors[text]


@dataclass
class FakeEntities:
    error: Exception | None = None
    delay_s: float = 0.0
    calls: int = 0

    async def extract(self, texts: Sequence[str]) -> list[tuple[Entity, ...]]:
        self.calls += 1
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return [() for _ in texts]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def answer(text: str) -> ChatResult:
    return ChatResult("chatcmpl-v", "verifier", text, "stop", None)


@pytest.fixture
async def client() -> AsyncIterator[AsyncQdrantClient]:
    qdrant = AsyncQdrantClient(location=":memory:")
    yield qdrant
    await qdrant.close()


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder({STORED: SAME, PARAPHRASE: SAME, NEAR_MISS: SAME, "far": FAR})


def lookup(
    client: AsyncQdrantClient,
    embedder: FakeEmbedder,
    *,
    entities: FakeEntities | None = None,
    verifier: FakeProvider | None = None,
    timeout_s: float = 0.25,
    clock: Clock | None = None,
    dim: int = DIM,
    model_busy: Callable[[], bool] | None = None,
) -> SemanticLookup:
    return SemanticLookup(
        SemanticCache(client, dim=dim),
        embedder,
        entities or FakeEntities(),
        Verifier(verifier, model="verifier") if verifier is not None else None,
        timeout_s=timeout_s,
        embedding_model="embed-model",
        clock=clock or Clock(),
        **({"model_busy": model_busy} if model_busy is not None else {}),
    )


async def started(l2: SemanticLookup) -> SemanticLookup:
    await l2.start()
    return l2


async def store(
    l2: SemanticLookup,
    prompt: str = STORED,
    *,
    vector: tuple[float, ...] = SAME,
    tenant: uuid.UUID = TENANT_A,
    n: int = 1,
) -> None:
    await l2.write(
        scope(prompt, tenant=tenant, n=n),
        vector,
        answer=ANSWER,
        usage=CachedUsage(prompt_tokens=9, completion_tokens=2),
        created_at=NOW,
        now=NOW,
    )


# --- lookup ----------------------------------------------------------------------------------


async def test_empty_cache_is_a_miss_and_keeps_the_vector(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))

    result = await l2.lookup(scope(), read=True, now=NOW)

    assert result.hit is None
    assert result.vector == SAME
    assert result.outcome == "no_candidate"
    assert embedder.calls == [STORED]  # the prefix is the embedder's job


async def test_written_entry_is_found_with_its_answer_and_usage(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))
    await store(l2)
    observed = REGISTRY.get_sample_value("l2_similarity_count") or 0.0

    result = await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)

    assert REGISTRY.get_sample_value("l2_similarity_count") == observed + 1
    assert result.outcome == "hit"
    assert result.hit is not None
    assert result.hit.answer == ANSWER
    assert result.hit.usage == CachedUsage(prompt_tokens=9, completion_tokens=2)
    assert result.hit.model == "chat-model"


async def test_near_miss_is_rejected_by_the_mismatch_guard(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))
    await store(l2)

    result = await l2.lookup(scope(NEAR_MISS, n=2), read=True, now=NOW)

    assert result.hit is None
    assert result.outcome == "mismatch:numbers"


async def test_later_candidate_is_served_when_the_best_one_mismatches(
    client: AsyncQdrantClient,
) -> None:
    embedder = FakeEmbedder({NEAR_MISS: SAME, PARAPHRASE: BORDERLINE, STORED: SAME})
    l2 = await started(lookup(client, embedder))
    await store(l2, NEAR_MISS, vector=SAME, n=1)  # best score, wrong number
    await store(l2, PARAPHRASE, vector=BORDERLINE, n=2)  # 0.92, same question

    result = await l2.lookup(scope(STORED, n=3), read=True, now=NOW)

    assert result.hit is not None
    assert result.hit.prompt_norm == PARAPHRASE


async def test_other_tenant_never_sees_the_entry(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))
    await store(l2, tenant=TENANT_A)

    result = await l2.lookup(scope(tenant=TENANT_B), read=True, now=NOW)

    assert result.hit is None
    assert result.outcome == "no_candidate"


async def test_flushed_namespace_never_sees_the_entry(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))
    await store(l2)

    assert (await l2.lookup(scope(ns=2), read=True, now=NOW)).hit is None


async def test_refresh_embeds_for_the_write_but_never_reads(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))
    await store(l2)

    result = await l2.lookup(scope(), read=False, now=NOW)

    assert result.hit is None
    assert result.vector == SAME
    assert result.outcome == "not_read"


async def test_embedding_failure_is_a_miss_without_a_vector(client: AsyncQdrantClient) -> None:
    embedder = FakeEmbedder({}, error=EmbeddingUnavailableError("embedding failed"))
    l2 = await started(lookup(client, embedder))

    result = await l2.lookup(scope(), read=True, now=NOW)

    assert (result.hit, result.vector, result.outcome) == (None, None, "unavailable")


async def test_search_failure_keeps_the_vector_for_the_write(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    l2 = await started(lookup(client, embedder))

    async def broken(*args: object, **kwargs: object) -> None:
        raise SemanticCacheUnavailableError("search")

    monkeypatch.setattr(SemanticCache, "search", broken)

    result = await l2.lookup(scope(), read=True, now=NOW)

    assert (result.hit, result.vector, result.outcome) == (None, SAME, "unavailable")


async def test_unexpected_error_is_a_miss(client: AsyncQdrantClient) -> None:
    embedder = FakeEmbedder({}, error=ValueError(STORED))
    l2 = await started(lookup(client, embedder))

    result = await l2.lookup(scope(), read=True, now=NOW)

    assert (result.hit, result.outcome) == (None, "error")


async def test_slow_embedding_times_out_within_the_l2_deadline(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    embedder.delay_s = 5
    l2 = await started(lookup(client, embedder, timeout_s=0.05))
    loop = asyncio.get_running_loop()
    started_at = loop.time()

    result = await l2.lookup(scope(), read=True, now=NOW)

    assert (result.hit, result.vector, result.outcome) == (None, None, "timeout")
    assert loop.time() - started_at < 1.0


async def test_slow_ner_times_out_but_the_vector_is_kept(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder, entities=FakeEntities(delay_s=5), timeout_s=0.1))
    await store(l2)

    result = await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)

    assert (result.hit, result.vector, result.outcome) == (None, SAME, "timeout")


async def test_ner_failure_is_uncertain_so_a_miss(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    entities = FakeEntities(error=RuntimeError(STORED))
    l2 = await started(lookup(client, embedder, entities=entities))
    await store(l2)

    result = await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)

    assert result.hit is None
    assert result.outcome == "mismatch:uncertain"


async def test_ner_runs_only_when_there_is_a_candidate(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    entities = FakeEntities()
    l2 = await started(lookup(client, embedder, entities=entities))

    await l2.lookup(scope(), read=True, now=NOW)

    assert entities.calls == 0


async def test_cancellation_propagates(client: AsyncQdrantClient, embedder: FakeEmbedder) -> None:
    embedder.delay_s = 5
    l2 = await started(lookup(client, embedder, timeout_s=10))
    task = asyncio.create_task(l2.lookup(scope(), read=True, now=NOW))
    await asyncio.sleep(0.01)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


# --- verifier --------------------------------------------------------------------------------


async def borderline_l2(
    client: AsyncQdrantClient, provider: FakeProvider, **kwargs: Any
) -> SemanticLookup:
    embedder = FakeEmbedder({STORED: BORDERLINE, PARAPHRASE: SAME})
    l2 = await started(lookup(client, embedder, verifier=provider, **kwargs))
    await store(l2, STORED, vector=BORDERLINE)
    return l2


async def test_the_verifier_is_skipped_while_the_model_is_busy(
    client: AsyncQdrantClient,
) -> None:
    # FM-7, ADR-015: the verifier model is the fallback; while requests queue (or the primary
    # is broken) it would compete with real traffic, so a borderline candidate is a miss.
    provider = FakeProvider(result=answer("YES"))
    waiting = [1]
    l2 = await borderline_l2(client, provider, model_busy=lambda: waiting[0] > 0)

    busy = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)
    waiting[0] = 0
    idle = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)

    assert (busy.hit, busy.outcome) == (None, "verify:model_busy")
    assert idle.outcome == "hit:verified"
    assert provider.calls == [("chat", "verifier")]  # only the idle lookup asked


async def test_a_failing_model_busy_hook_is_a_miss_not_an_error(
    client: AsyncQdrantClient,
) -> None:
    def broken() -> bool:
        raise RuntimeError("router bug")

    provider = FakeProvider(result=answer("YES"))
    l2 = await borderline_l2(client, provider, model_busy=broken)

    result = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)

    assert (result.hit, result.outcome) == (None, "verify:model_busy")
    assert provider.calls == []


async def test_borderline_candidate_is_served_when_the_verifier_says_yes(
    client: AsyncQdrantClient,
) -> None:
    provider = FakeProvider(result=answer("YES"))
    l2 = await borderline_l2(client, provider)

    result = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)

    assert result.hit is not None
    assert result.outcome == "hit:verified"
    assert provider.calls == [("chat", "verifier")]


async def test_borderline_candidate_is_rejected_when_the_verifier_says_no(
    client: AsyncQdrantClient,
) -> None:
    provider = FakeProvider(result=answer("NO"))
    l2 = await borderline_l2(client, provider)

    result = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)

    assert result.hit is None
    assert result.vector == SAME  # still written after the model answers
    assert result.outcome == "verify:different"


async def test_band_zero_never_calls_the_verifier(client: AsyncQdrantClient) -> None:
    provider = FakeProvider(result=answer("NO"))
    l2 = await borderline_l2(client, provider)

    result = await l2.lookup(scope(PARAPHRASE, n=2, band=0.0), read=True, now=NOW)

    assert result.outcome == "hit"
    assert provider.calls == []


async def test_confident_score_skips_the_verifier(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    provider = FakeProvider(result=answer("NO"))
    l2 = await started(lookup(client, embedder, verifier=provider))
    await store(l2)  # score 1.0 >= 0.9 + 0.05

    result = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)

    assert result.outcome == "hit"
    assert provider.calls == []


async def test_verifier_has_its_own_deadline_outside_the_l2_one(
    client: AsyncQdrantClient,
) -> None:
    provider = FakeProvider(result=answer("YES"), chat_delay_s=0.2)
    l2 = await borderline_l2(client, provider, timeout_s=0.1)

    result = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)

    assert result.outcome == "hit:verified"


async def test_verifier_timeout_is_a_miss(client: AsyncQdrantClient) -> None:
    provider = FakeProvider(result=answer("YES"), chat_delay_s=5)
    l2 = await borderline_l2(client, provider)
    l2_verifier = Verifier(provider, model="verifier", timeout_s=0.05)
    l2._verifier = l2_verifier  # noqa: SLF001 - a short deadline keeps the test fast

    result = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)

    assert (result.hit, result.outcome) == (None, "verify:timeout")


async def test_borderline_without_a_verifier_is_a_miss(
    client: AsyncQdrantClient,
) -> None:
    embedder = FakeEmbedder({STORED: BORDERLINE, PARAPHRASE: SAME})
    l2 = await started(lookup(client, embedder, verifier=None))
    await store(l2, STORED, vector=BORDERLINE)

    result = await l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW)

    assert (result.hit, result.outcome) == (None, "verify:unavailable")


async def test_second_verification_at_once_is_shed_as_busy(client: AsyncQdrantClient) -> None:
    provider = FakeProvider(result=answer("YES"), chat_delay_s=0.2)
    l2 = await borderline_l2(client, provider)
    query = scope(PARAPHRASE, n=2, band=0.05)

    first, second = await asyncio.gather(
        l2.lookup(query, read=True, now=NOW), l2.lookup(query, read=True, now=NOW)
    )

    assert sorted([first.outcome, second.outcome]) == ["hit:verified", "verify:busy"]
    assert provider.calls == [("chat", "verifier")]


async def test_verifier_slot_is_freed_after_a_failure(client: AsyncQdrantClient) -> None:
    provider = FakeProvider(result=RuntimeError("down"))
    l2 = await borderline_l2(client, provider)
    query = scope(PARAPHRASE, n=2, band=0.05)

    first = await l2.lookup(query, read=True, now=NOW)
    second = await l2.lookup(query, read=True, now=NOW)

    assert first.outcome == second.outcome == "verify:error"


# --- readiness and the write -----------------------------------------------------------------


async def test_collection_mismatch_at_start_leaves_l2_off_without_raising(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    await started(lookup(client, embedder, dim=DIM))  # creates the 4-dim collection
    l2 = lookup(client, embedder, dim=8)

    with structlog.testing.capture_logs() as logs:
        await l2.start()
        result = await l2.lookup(scope(), read=True, now=NOW)

    assert not l2.ready
    assert l2.last_failure == "CollectionMismatchError"  # shown by /readyz (ADR-015)
    assert (result.hit, result.vector, result.outcome) == (None, None, "unavailable")
    assert embedder.calls == []
    assert {
        "event": "l2_unavailable",
        "error_class": "CollectionMismatchError",
        "log_level": "warning",
    } in logs


async def test_l2_retries_the_collection_after_the_interval(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    l2 = lookup(client, embedder, clock=clock)
    original = SemanticCache.ensure_collection

    async def down(self: SemanticCache) -> None:
        raise SemanticCacheUnavailableError("ensure_collection")

    monkeypatch.setattr(SemanticCache, "ensure_collection", down)
    await l2.start()
    assert l2.last_failure is not None
    monkeypatch.setattr(SemanticCache, "ensure_collection", original)

    clock.now += L2_RETRY_S - 1
    assert (await l2.lookup(scope(), read=True, now=NOW)).outcome == "unavailable"
    clock.now += 2
    assert (await l2.lookup(scope(), read=True, now=NOW)).outcome == "unavailable"  # no wait
    assert l2._retry is not None  # noqa: SLF001
    await l2._retry  # noqa: SLF001 - the background retry
    assert (await l2.lookup(scope(), read=True, now=NOW)).outcome == "no_candidate"
    assert l2.ready
    assert l2.last_failure is None  # cleared once it is back
    assert await client.collection_exists(COLLECTION)


async def test_write_stores_prompt_answer_and_embedding_model(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))

    await store(l2)

    points, _ = await client.scroll(COLLECTION, with_payload=True)
    assert len(points) == 1
    payload = points[0].payload or {}
    assert payload["prompt_norm"] == STORED
    assert payload["answer"] == ANSWER
    assert payload["embedding_model"] == "embed-model"
    assert payload["tenant_id"] == str(TENANT_A)
    assert payload["expires_at"] == NOW + 3600


async def test_write_is_skipped_while_l2_is_not_ready(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = lookup(client, embedder)  # never started

    await store(l2)

    assert not await client.collection_exists(COLLECTION)


async def test_write_failure_is_logged_by_class_and_never_raises(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    l2 = await started(lookup(client, embedder))

    async def broken(*args: object, **kwargs: object) -> None:
        raise SemanticCacheUnavailableError("upsert")

    monkeypatch.setattr(SemanticCache, "upsert", broken)

    with structlog.testing.capture_logs() as logs:
        await store(l2)

    assert logs == [
        {
            "event": "cache_unavailable",
            "error_class": "SemanticCacheUnavailableError",
            "outcome": "l2_write",
            "log_level": "warning",
        }
    ]


async def test_invalid_write_is_logged_as_failed(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))

    with structlog.testing.capture_logs() as logs:
        await l2.write(
            scope(),
            SAME,
            answer="",
            usage=CachedUsage(prompt_tokens=1, completion_tokens=1),
            created_at=NOW,
            now=NOW,
        )

    assert [entry["event"] for entry in logs] == ["cache_write_failed"]
    assert await client.count(COLLECTION) is not None


async def test_record_hit_counts_hits(client: AsyncQdrantClient, embedder: FakeEmbedder) -> None:
    l2 = await started(lookup(client, embedder))
    await store(l2)
    hit = (await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)).hit
    assert hit is not None and hit.hit_count == 0

    await l2.record_hit(scope(PARAPHRASE, n=2), hit)
    again = (await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)).hit

    assert again is not None and again.hit_count == 1


async def test_logs_hold_labels_only(client: AsyncQdrantClient, embedder: FakeEmbedder) -> None:
    l2 = await started(lookup(client, embedder, entities=FakeEntities(error=RuntimeError(STORED))))
    await store(l2)

    with structlog.testing.capture_logs() as logs:
        await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)
        await l2.lookup(scope(NEAR_MISS, n=3), read=True, now=NOW)

    text = repr(logs)
    for secret in ("canary", "refund", ANSWER):
        assert secret not in text


# --- edges -----------------------------------------------------------------------------------


def test_timeout_must_be_positive(client: AsyncQdrantClient, embedder: FakeEmbedder) -> None:
    with pytest.raises(ValueError, match="timeout_s must be positive"):
        lookup(client, embedder, timeout_s=0)


async def test_hung_start_times_out_and_leaves_l2_off(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gateway.pipeline.l2 as l2_module

    async def hang(self: SemanticCache) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(SemanticCache, "ensure_collection", hang)
    monkeypatch.setattr(l2_module, "START_TIMEOUT_S", 0.05)
    l2 = lookup(client, embedder)

    with structlog.testing.capture_logs() as logs:
        await l2.start()

    assert not l2.ready
    assert l2.last_failure == "TimeoutError"
    assert logs[-1]["error_class"] == "TimeoutError"


async def test_record_hit_failure_is_logged_and_never_raises(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    l2 = await started(lookup(client, embedder))
    await store(l2)
    hit = (await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)).hit
    assert hit is not None

    async def broken(*args: object, **kwargs: object) -> None:
        raise SemanticCacheUnavailableError("record_hit")

    monkeypatch.setattr(SemanticCache, "record_hit", broken)

    with structlog.testing.capture_logs() as logs:
        await l2.record_hit(scope(PARAPHRASE, n=2), hit)

    assert logs[0]["outcome"] == "l2_hit_count"


async def test_record_hit_never_touches_another_tenants_point(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    l2 = await started(lookup(client, embedder))
    await store(l2, tenant=TENANT_A)
    hit = (await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)).hit
    assert hit is not None

    await l2.record_hit(scope(PARAPHRASE, n=2, tenant=TENANT_B), hit)  # wrong tenant
    again = (await l2.lookup(scope(PARAPHRASE, n=2), read=True, now=NOW)).hit

    assert again is not None and again.hit_count == 0


async def test_unexpected_start_failure_leaves_l2_off(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def odd(self: SemanticCache) -> None:
        raise AttributeError("config")

    monkeypatch.setattr(SemanticCache, "ensure_collection", odd)
    l2 = lookup(client, embedder)

    await l2.start()

    assert not l2.ready


def test_reprs_hide_point_ids_and_text() -> None:
    from gateway.cache.semantic import SemanticCandidate
    from gateway.pipeline.l2 import L2Result

    pid = uuid.uuid4()
    candidate = SemanticCandidate(
        pid,
        0.95,
        STORED,
        ANSWER,
        "m",
        CachedUsage(prompt_tokens=1, completion_tokens=1),
        NOW,
        0,
        NOW + 60,
    )
    text = repr(L2Result(candidate, SAME, "hit")) + repr(candidate) + repr(scope())
    assert str(pid) not in text and "canary" not in text


async def test_search_failure_turns_l2_off_until_a_background_check_passes(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    l2 = await started(lookup(client, embedder))
    original = SemanticCache.search

    async def broken(*args: object, **kwargs: object) -> None:
        raise SemanticCacheUnavailableError("search")

    monkeypatch.setattr(SemanticCache, "search", broken)
    await l2.lookup(scope(), read=True, now=NOW)
    assert not l2.ready
    assert l2.last_failure == "SemanticCacheUnavailableError"
    monkeypatch.setattr(SemanticCache, "search", original)

    assert (await l2.lookup(scope(), read=True, now=NOW)).outcome == "unavailable"
    assert l2._retry is not None  # noqa: SLF001
    await l2._retry  # noqa: SLF001
    assert (await l2.lookup(scope(), read=True, now=NOW)).outcome == "no_candidate"


async def test_write_failure_turns_l2_off(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    l2 = await started(lookup(client, embedder))

    async def broken(*args: object, **kwargs: object) -> None:
        raise SemanticCacheUnavailableError("upsert")

    monkeypatch.setattr(SemanticCache, "upsert", broken)
    await store(l2)

    assert not l2.ready


async def test_embedding_failure_keeps_l2_on(client: AsyncQdrantClient) -> None:
    embedder = FakeEmbedder({}, error=EmbeddingUnavailableError("embedding failed"))
    l2 = await started(lookup(client, embedder))

    await l2.lookup(scope(), read=True, now=NOW)

    assert l2.ready  # Ollama trouble says nothing about Qdrant


async def test_close_cancels_a_pending_retry(
    client: AsyncQdrantClient, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(self: SemanticCache) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(SemanticCache, "ensure_collection", hang)
    l2 = lookup(client, embedder)
    await l2.lookup(scope(), read=True, now=NOW)  # schedules the retry
    retry = l2._retry  # noqa: SLF001
    assert retry is not None

    await l2.close()

    assert retry.cancelled()


async def test_long_texts_skip_ner_and_are_uncertain(
    client: AsyncQdrantClient, embedder: FakeEmbedder
) -> None:
    from gateway.pipeline.l2 import NER_MAX_CHARS

    long_prompt = STORED + " x" * NER_MAX_CHARS
    long_paraphrase = PARAPHRASE + " x" * NER_MAX_CHARS
    embedder.vectors.update({long_prompt: SAME, long_paraphrase: SAME})
    entities = FakeEntities()
    l2 = await started(lookup(client, embedder, entities=entities))
    await store(l2, long_prompt)

    result = await l2.lookup(scope(long_paraphrase, n=2), read=True, now=NOW)

    assert result.outcome == "mismatch:uncertain"
    assert entities.calls == 0


async def test_verifier_slot_is_freed_when_the_request_is_cancelled(
    client: AsyncQdrantClient,
) -> None:
    provider = FakeProvider(result=answer("YES"), chat_delay_s=5)
    l2 = await borderline_l2(client, provider)
    task = asyncio.create_task(l2.lookup(scope(PARAPHRASE, n=2, band=0.05), read=True, now=NOW))
    await asyncio.sleep(0.05)
    assert l2._verifying  # noqa: SLF001

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not l2._verifying  # noqa: SLF001
