"""One real Presidio detector per test session: loading spaCy takes seconds and ~300 MB."""

import pytest

from gateway.config import Settings
from gateway.guardrails.pii import PiiDetector, shared_pii_detector


@pytest.fixture(scope="session")
def detector() -> PiiDetector:
    return shared_pii_detector(Settings.model_fields["spacy_model"].default)  # same as the app
