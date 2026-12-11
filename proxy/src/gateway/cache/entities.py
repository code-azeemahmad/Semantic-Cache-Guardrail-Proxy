"""Named entities for the L2 mismatch guard (docs/design.md section 5 step 2, ADR-015).

A second copy of `SPACY_MODEL` loaded with only its `ner` component (the PII scan keeps its
tokenizer-only pipeline, ADR-012). It runs only when L2 has a candidate, on its own single
thread so it never queues behind PII scans; a call cancelled while waiting for the thread is
dropped. Entity texts are prompt content: never log them (`Entity`'s repr hides the text).
"""

import asyncio
import functools
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Final, Protocol

import spacy

from gateway.cache.mismatch import ENTITY_LABELS, Entity

NER: Final = "ner"
_WARM_UP: Final = ("Warm-up: John Smith flew from Paris to Berlin on Monday.",)


class EntityExtractorError(Exception):
    """The model is missing or failed to load; the message never holds text."""


class EntityExtractor(Protocol):
    async def extract(self, texts: Sequence[str]) -> list[tuple[Entity, ...]]:
        """One tuple per text, in order. Raises on failure (the caller treats it as None)."""
        ...


class SpacyEntityExtractor:
    def __init__(self, nlp: Any) -> None:
        self._nlp = nlp
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ner")

    def extract_sync(self, texts: Sequence[str]) -> list[tuple[Entity, ...]]:
        return [
            tuple(Entity(e.label_, e.text) for e in doc.ents if e.label_ in ENTITY_LABELS)
            for doc in self._nlp.pipe(list(texts))
        ]

    async def extract(self, texts: Sequence[str]) -> list[tuple[Entity, ...]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, self.extract_sync, tuple(texts))

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


@functools.cache
def shared_entity_extractor(model_name: str) -> SpacyEntityExtractor:
    """One extractor per process and model, never closed (as `shared_pii_detector`): the
    weights are read-only, and a copy per app instance (tests build many) would pile up
    memory. Failures are not cached."""
    return load_entity_extractor(model_name)


def load_entity_extractor(model_name: str) -> SpacyEntityExtractor:
    """Load the installed model (never download) with every component but `ner` excluded
    (not loaded at all), and warm it up. Blocking: call it off the event loop."""
    if not spacy.util.is_package(model_name):
        raise EntityExtractorError("spacy model not installed")
    failure: str | None = None
    try:
        meta = spacy.info(model_name)  # type: ignore[attr-defined]
        components = meta.get("components", []) if isinstance(meta, dict) else []
        nlp = spacy.load(model_name, exclude=[c for c in components if c != NER])
        if nlp.pipe_names != [NER]:
            failure = "ner component missing"
    except Exception as exc:
        failure = type(exc).__name__
    if failure is not None:
        raise EntityExtractorError(failure)  # outside `except`: nothing chained
    extractor = SpacyEntityExtractor(nlp)
    extractor.extract_sync(_WARM_UP)
    return extractor
