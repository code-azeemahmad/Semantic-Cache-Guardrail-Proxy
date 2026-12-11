"""Step 8 (L2 lookup) and the L2 half of step 13 (docs/design.md section 5, ADR-015).

`lookup`: embed the normalized prompt, search the tenant's live points, run the mismatch
guard (with NER on the query and the candidates), all under one `L2_TIMEOUT_MS` deadline.
Then, only for a borderline best survivor and a tenant with `verify_band > 0`, one verifier
call with its own 1.5 s deadline, never two at a time in the process (busy → miss).

Every failure is a miss with a fixed outcome label and the error class logged; only
cancellation propagates. Qdrant being down or holding a collection of another shape at
startup leaves L2 off, and so does a Qdrant failure later (the collection may be gone);
`ensure_collection` is then retried in the background, at most once per `L2_RETRY_S`, while
requests skip L2 at once. NER is given at most `NER_MAX_CHARS` per text (longer: uncertain),
so one long prompt cannot hold the shared NER thread for long.
Nothing here logs a prompt, an answer, an entity, a vector, a digest or a point ID.
"""

import asyncio
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final

import structlog

from gateway.cache.entities import EntityExtractor
from gateway.cache.exact import CachedUsage
from gateway.cache.keys import CacheKey
from gateway.cache.mismatch import Entity, check_mismatch
from gateway.cache.semantic import (
    CollectionMismatchError,
    SemanticCache,
    SemanticCacheUnavailableError,
    SemanticCandidate,
    SemanticEntry,
)
from gateway.cache.verifier import Verifier, VerifyOutcome, should_verify
from gateway.metrics import prom
from gateway.providers.embeddings import Embedder, EmbeddingError

logger = structlog.get_logger(__name__)

L2_RETRY_S: Final = 30.0  # how often a request may retry ensure_collection while L2 is off
START_TIMEOUT_S: Final = 10.0  # ensure_collection (up to 9 Qdrant calls), startup or retry
NER_MAX_CHARS: Final = 2_000  # per text; same bound as the verifier's
_UNAVAILABLE: Final = (EmbeddingError, SemanticCacheUnavailableError, CollectionMismatchError)


@dataclass(frozen=True, slots=True)
class L2Scope:
    """One request's L2 scope. Tenant and namespace come only from the principal; the key and
    the prompt from the same checked request as the L1 digest."""

    tenant_id: uuid.UUID
    ns: int
    model: str  # the resolved model
    key: CacheKey = field(repr=False)
    prompt_norm: str = field(repr=False)  # the normalized single user message
    threshold: float
    verify_band: float
    ttl_s: int


@dataclass(frozen=True, slots=True)
class L2Result:
    hit: SemanticCandidate | None = field(repr=False)
    vector: tuple[float, ...] | None = field(repr=False)  # reused by the write
    outcome: str  # a fixed label, safe for logs


def _error(exc: Exception) -> str:
    return type(exc).__name__


class SemanticLookup:
    def __init__(
        self,
        cache: SemanticCache,
        embedder: Embedder,
        entities: EntityExtractor,
        verifier: Verifier | None,
        *,
        timeout_s: float,
        embedding_model: str,
        clock: Callable[[], float] = time.monotonic,
        model_busy: Callable[[], bool] = lambda: False,
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self._cache = cache
        self._embedder = embedder
        self._entities = entities
        self._verifier = verifier
        self._timeout_s = timeout_s
        self._embedding_model = embedding_model
        self._clock = clock
        self._model_busy = model_busy  # queue has waiters or the primary's breaker is not closed
        self._ready = False
        self._retry_at = 0.0
        self._retry: asyncio.Task[None] | None = None
        self._verifying = False
        self._last_failure: str | None = None

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def last_failure(self) -> str | None:
        """Why L2 is off: the error class of the last failed start or Qdrant call (for
        `/readyz`; ADR-015: a collection mismatch shows here), None once it is back."""
        return self._last_failure

    async def start(self) -> None:
        """Create or check the collection. Never raises (except cancellation): on failure
        L2 stays off until a later retry succeeds."""
        try:
            async with asyncio.timeout(START_TIMEOUT_S):
                await self._ensure()
        except TimeoutError:
            self._last_failure = "TimeoutError"
            logger.warning("l2_unavailable", error_class="TimeoutError")

    async def _ensure(self) -> None:
        self._retry_at = self._clock() + L2_RETRY_S  # before awaiting: one retry at a time
        try:
            await self._cache.ensure_collection()
        except Exception as exc:  # any failure leaves L2 off (ADR-015); never CancelledError
            self._last_failure = _error(exc)
            logger.warning("l2_unavailable", error_class=self._last_failure)
            return
        self._ready = True
        self._last_failure = None

    def _busy(self) -> bool:
        """The model_busy hook, never raising (lookup must not): an error counts as busy."""
        try:
            return self._model_busy()
        except Exception as exc:
            logger.warning("l2_model_busy_failed", error_class=_error(exc))
            return True

    def _is_ready(self) -> bool:
        """Never waits: a due retry runs as one background task, outside any request."""
        running = self._retry is not None and not self._retry.done()
        if not self._ready and not running and self._clock() >= self._retry_at:
            self._retry_at = self._clock() + L2_RETRY_S
            self._retry = asyncio.create_task(self.start())
        return self._ready

    def _lost(self, exc: Exception) -> None:
        """A Qdrant failure after start: skip L2 until a background retry succeeds."""
        self._last_failure = _error(exc)
        if self._ready:
            self._ready = False
            self._retry_at = self._clock()  # the next request schedules the check

    async def close(self) -> None:
        if self._retry is not None and not self._retry.done():
            self._retry.cancel()
            await asyncio.gather(self._retry, return_exceptions=True)

    async def lookup(self, scope: L2Scope, *, read: bool, now: int) -> L2Result:
        """`read=False` (cache mode `refresh`) only embeds, for the write."""
        vector: tuple[float, ...] | None = None
        best: SemanticCandidate | None = None
        outcome = "error"
        try:
            async with asyncio.timeout(self._timeout_s):
                if not self._is_ready():
                    return L2Result(None, None, "unavailable")
                vector = await self._embedder.embed(scope.prompt_norm)
                if not read:
                    return L2Result(None, vector, "not_read")
                candidates = await self._cache.search(
                    scope.tenant_id,
                    scope.ns,
                    model=scope.model,
                    key=scope.key,
                    vector=vector,
                    threshold=scope.threshold,
                    now=now,
                )
                if candidates:  # only candidates at or above the tenant's threshold
                    prom.record_l2_similarity(max(c.score for c in candidates))
                best, outcome = await self._first_match(scope.prompt_norm, candidates)
        except TimeoutError:
            outcome = "timeout"
        except _UNAVAILABLE as exc:
            outcome = "unavailable"
            if isinstance(exc, SemanticCacheUnavailableError):
                self._lost(exc)
            logger.warning("cache_unavailable", error_class=_error(exc), outcome="l2_lookup")
        except Exception as exc:  # never CancelledError: a disconnect propagates
            outcome = "error"
            logger.error("l2_lookup_failed", error_class=_error(exc))
        if best is not None and should_verify(best.score, scope.threshold, scope.verify_band):
            best, outcome = await self._verify(scope.prompt_norm, best)
        logger.info("l2_lookup", outcome=outcome, similarity=round(best.score, 4) if best else None)
        return L2Result(best, vector, outcome)

    async def _first_match(
        self, query: str, candidates: Sequence[SemanticCandidate]
    ) -> tuple[SemanticCandidate | None, str]:
        """The best candidate that passes the mismatch guard (score order)."""
        if not candidates:
            return None, "no_candidate"
        entities = await self._extract([query, *(c.prompt_norm for c in candidates)])
        first_reason = ""
        for index, candidate in enumerate(candidates, start=1):
            query_entities = entities[0] if entities is not None else None
            candidate_entities = entities[index] if entities is not None else None
            result = check_mismatch(
                query, candidate.prompt_norm, query_entities, candidate_entities
            )
            if not result.mismatch:
                return candidate, "hit"
            if not first_reason and result.reason is not None:
                first_reason = result.reason.value
        return None, f"mismatch:{first_reason}"

    async def _extract(self, texts: list[str]) -> list[tuple[Entity, ...]] | None:
        """Entities per text, or None (uncertain: every candidate is a miss) on any failure
        or a text over `NER_MAX_CHARS`."""
        if any(len(text) > NER_MAX_CHARS for text in texts):
            return None
        try:
            found = await self._entities.extract(texts)
        except Exception as exc:  # the text of a spaCy error is not logged
            logger.warning("ner_failed", error_class=_error(exc))
            return None
        return found if len(found) == len(texts) else None

    async def _verify(
        self, query: str, candidate: SemanticCandidate
    ) -> tuple[SemanticCandidate | None, str]:
        """At most one verifier call in the process: the verifier model is the fallback
        model, and Ollama runs one request per model (OLLAMA_NUM_PARALLEL=1)."""
        if self._verifier is None:
            return None, "verify:unavailable"
        if self._busy():  # the verifier model is the fallback: leave it to real requests
            return None, "verify:model_busy"
        if self._verifying:
            return None, "verify:busy"
        self._verifying = True
        try:
            verdict = await self._verifier.verify(query, candidate.prompt_norm)
        finally:
            self._verifying = False
        if verdict is VerifyOutcome.SAME:
            return candidate, "hit:verified"
        return None, f"verify:{verdict.value}"

    async def write(
        self,
        scope: L2Scope,
        vector: tuple[float, ...],
        *,
        answer: str,
        usage: CachedUsage,
        created_at: int,
        now: int,
    ) -> None:
        """Upsert the answer with the step-8 vector. Never raises (except cancellation): the
        answer was already delivered."""
        if not self._ready:
            return
        try:
            entry = SemanticEntry(
                prompt_norm=scope.prompt_norm,
                answer=answer,
                model=scope.model,
                usage=usage,
                created_at=created_at,
                embedding_model=self._embedding_model,
            )
            await self._cache.upsert(
                scope.tenant_id, scope.ns, scope.key, entry, vector, now=now, ttl_s=scope.ttl_s
            )
        except SemanticCacheUnavailableError as exc:
            self._lost(exc)
            logger.warning("cache_unavailable", error_class=_error(exc), outcome="l2_write")
        except Exception as exc:  # a ValidationError's text holds the answer: class only
            logger.error("cache_write_failed", error_class=_error(exc), outcome="l2_write")

    async def record_hit(self, scope: L2Scope, hit: SemanticCandidate) -> None:
        """Best effort; never raises (except cancellation)."""
        try:
            await self._cache.record_hit(scope.tenant_id, scope.ns, hit.point_id, hit.hit_count)
        except Exception as exc:
            logger.warning("cache_unavailable", error_class=_error(exc), outcome="l2_hit_count")
