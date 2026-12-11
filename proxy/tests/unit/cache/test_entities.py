"""T5.5: NER for the mismatch guard (`cache/entities.py`): a NER-only copy of SPACY_MODEL."""

import asyncio
from collections.abc import Iterator

import pytest

from gateway.cache.entities import (
    EntityExtractorError,
    SpacyEntityExtractor,
    load_entity_extractor,
)
from gateway.cache.mismatch import ENTITY_LABELS, Entity, check_mismatch
from gateway.config import Settings


@pytest.fixture(scope="module")
def extractor() -> Iterator[SpacyEntityExtractor]:
    loaded = load_entity_extractor(Settings(_env_file=None).spacy_model)  # type: ignore[call-arg]
    yield loaded
    loaded.close()


def test_only_the_ner_component_is_loaded(extractor: SpacyEntityExtractor) -> None:
    assert extractor._nlp.pipe_names == ["ner"]  # noqa: SLF001


async def test_entities_per_text_in_order(extractor: SpacyEntityExtractor) -> None:
    found = await extractor.extract(
        ["Is the office of John Smith in Paris?", "What is two plus two?", ""]
    )

    assert len(found) == 3
    assert Entity("PERSON", "John Smith") in found[0]
    assert Entity("GPE", "Paris") in found[0]
    assert found[2] == ()


async def test_only_compared_labels_are_kept(extractor: SpacyEntityExtractor) -> None:
    found = await extractor.extract(["I bought 3 apples, my second purchase today."])

    assert all(entity.label in ENTITY_LABELS for entity in found[0])
    assert not any(entity.label in {"CARDINAL", "ORDINAL"} for entity in found[0])


async def test_guard_rejects_a_different_person(extractor: SpacyEntityExtractor) -> None:
    query, candidate = "Where was John Smith born?", "Where was Jane Smith born?"
    entities = await extractor.extract([query, candidate])

    mismatch, reason = check_mismatch(query, candidate, entities[0], entities[1])

    assert mismatch
    assert reason is not None and reason.value == "entities"


async def test_cancelled_waiter_drops_its_queued_job(extractor: SpacyEntityExtractor) -> None:
    texts = ["Paris is in France. " * 400] * 4
    first = asyncio.create_task(extractor.extract(texts))
    second = asyncio.create_task(extractor.extract(texts))
    await asyncio.sleep(0)

    second.cancel()

    assert len(await first) == 4
    with pytest.raises(asyncio.CancelledError):
        await second


def test_missing_model_fails_with_fixed_text() -> None:
    with pytest.raises(EntityExtractorError, match="^spacy model not installed$"):
        load_entity_extractor("xx_not_a_model")


def test_load_failure_is_unchained(monkeypatch: pytest.MonkeyPatch) -> None:
    import spacy

    def broken(*args: object, **kwargs: object) -> None:
        raise OSError("secret path /home/x")

    monkeypatch.setattr(spacy, "load", broken)

    with pytest.raises(EntityExtractorError, match="^OSError$") as info:
        load_entity_extractor(Settings(_env_file=None).spacy_model)  # type: ignore[call-arg]
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_model_without_ner_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    import spacy

    monkeypatch.setattr(spacy, "info", lambda name: {"components": ["ner", "tagger"]})
    real_load = spacy.load
    monkeypatch.setattr(
        spacy, "load", lambda name, exclude: real_load(name, exclude=["ner", "tok2vec"])
    )

    with pytest.raises(EntityExtractorError, match="^ner component missing$"):
        load_entity_extractor(Settings(_env_file=None).spacy_model)  # type: ignore[call-arg]


def test_shared_extractor_is_loaded_once_per_model() -> None:
    from gateway.cache.entities import shared_entity_extractor

    name = Settings(_env_file=None).spacy_model  # type: ignore[call-arg]

    assert shared_entity_extractor(name) is shared_entity_extractor(name)
