"""One real Presidio detector per test session: loading spaCy takes seconds and ~300 MB."""

from collections.abc import Iterator

import pytest

from gateway.config import Settings
from gateway.guardrails.pii import PiiDetector, build_pii_detector


@pytest.fixture(scope="session")
def detector() -> Iterator[PiiDetector]:
    built = build_pii_detector(Settings.model_fields["spacy_model"].default)
    yield built
    built.close()
